"""Core service layer for Switch Workflows (Spotlight Canvas).

Both the Gateway REST API (`/gateway/workflows/*`) and Switch Buddy MCP tools
invoke `WorkflowService` so Board clicks, Buddy edits, sandbox sweeps, and
Go Live promotions enforce the exact same invariants.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal, cast

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.agent_templates import template_kind
from switch_core.chats import MEMBER_CLIENT_TYPE
from switch_core.chats.views import MESSAGE_EVENT_TYPE
from switch_core.connections.loader import CATALOG
from switch_core.connections.loader import Connection as CatalogConnection
from switch_core.db.models import (
    Agent,
    AgentSessionActivityItem,
    Client,
    ClientRoom,
    CollaborationBridge,
    Message,
    Room,
    ServiceConnection,
    ServiceGrant,
    Template,
    User,
    WorkflowDraft,
    require_tenant_id,
    room_agents,
)
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.retention_store import RetentionStore
from switch_core.db.stores.room_group_store import RoomGroupNameTaken, RoomGroupStore
from switch_core.db.stores.room_link_store import RoomLinkStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.template_store import TemplateNameTaken, TemplateStore
from switch_core.delivery.room_triggers import (
    SANDBOX_SAMPLE_EVENT_KEY,
    WORKFLOW_KICKOFF_KEY,
    HandoffTriggerConfig,
    RoomTriggerConfig,
    TriggerDeduplicator,
    evaluate_message_triggers,
    evaluate_reaction_triggers,
)
from switch_core.delivery.router import MessageRouter
from switch_core.messages.row import message_row, new_event_id, thread_root_of
from switch_core.room_service import RoleSpec, RoomCreateConfig, RoomService
from switch_core.user_changes import ROOM as ROOM_CHANGE_KIND
from switch_core.user_changes import UserChangePublisher
from switch_core.workflows.compiler import (
    WORKFLOW_SPEC_COMMENT_PREFIX,
    compile_workflow_to_template_v2,
    export_workflow_yaml,
    extract_workflow_spec_from_template,
)
from switch_core.workflows.models import (
    ConnectorStatusView,
    ConnectorTier,
    HandoffTriggerMatchView,
    RoomChannelBinding,
    SandboxAgentsProvisionResult,
    SandboxEventResult,
    SandboxSweepResult,
    TriggerMatchView,
    WorkflowAgentSpec,
    WorkflowConnectorSpec,
    WorkflowCounts,
    WorkflowDetailView,
    WorkflowExportView,
    WorkflowLifecycle,
    WorkflowPromoteResult,
    WorkflowProvisionedAgentView,
    WorkflowRoomSpec,
    WorkflowRoomView,
    WorkflowSpec,
    WorkflowSpecPatch,
    WorkflowSummaryRoomView,
    WorkflowSummaryView,
)
from switch_core.workflows.starters import (
    WorkflowStarterSampleEvent,
    WorkflowStarterView,
)
from switch_core.workflows.store import WorkflowDraftStore, WorkflowRevisionConflict

logger = logging.getLogger(__name__)

MAX_ACTIVE_SANDBOX_WORKFLOWS_PER_USER = 10
SWEEP_BATCH_SIZE = 500
WORKFLOW_ROOM_KEY_META = "workflow_room_key"
WORKFLOW_TRIGGERS_META = "workflow_triggers"
WORKFLOW_OWNER_META = "workflow_owner"
WORKFLOW_HANDOFFS_META = "workflow_handoffs"


class WorkflowError(Exception):
    """Base error raised by `WorkflowService`, carrying HTTP status & code."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        code: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.extra = extra or {}


class WorkflowNotFoundError(WorkflowError):
    def __init__(self, workflow_id: str) -> None:
        super().__init__(
            f"Workflow {workflow_id} not found.",
            status_code=404,
            code="workflow_not_found",
        )


class WorkflowValidationError(WorkflowError):
    def __init__(self, message: str, *, code: str = "workflow_invalid") -> None:
        super().__init__(message, status_code=400, code=code)


class WorkflowRevisionConflictError(WorkflowError):
    def __init__(self, workflow_id: str, expected: int, actual: int | None) -> None:
        super().__init__(
            f"Workflow {workflow_id} was modified concurrently (expected revision "
            f"{expected}, current is {actual}). Refresh and retry.",
            status_code=409,
            code="revision_conflict",
            extra={"expected_revision": expected, "current_revision": actual},
        )


class WorkflowQuotaExceededError(WorkflowError):
    def __init__(self, limit: int) -> None:
        super().__init__(
            f"Active sandbox workflow limit reached ({limit}). Archive or promote "
            "an existing draft before creating another.",
            status_code=429,
            code="sandbox_quota_exceeded",
            extra={"limit": limit},
        )


class WorkflowCeilingExceededError(WorkflowError):
    def __init__(self, service: str, requested_tier: str, ceiling: str) -> None:
        super().__init__(
            f"Connector '{service}' is connected with a '{ceiling}' ceiling; "
            f"cannot grant '{requested_tier}'. Reconnect with Write access first.",
            status_code=409,
            code="connector_ceiling_exceeded",
            extra={
                "service": service,
                "requested_tier": requested_tier,
                "ceiling": ceiling,
            },
        )


class WorkflowLiveRoomSweepError(WorkflowError):
    def __init__(self, workflow_id: str) -> None:
        super().__init__(
            f"Cannot sweep live workflow {workflow_id}: sweep is strictly "
            "restricted to sandbox rooms.",
            status_code=409,
            code="cannot_sweep_live_room",
        )


class WorkflowPromoteBlockedError(WorkflowError):
    def __init__(
        self,
        message: str,
        *,
        missing_connectors: list[str] | None = None,
        ceiling_violations: list[dict[str, str]] | None = None,
        private_channel_violations: list[str] | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=409,
            code="promote_blocked",
            extra={
                "missing_connectors": missing_connectors or [],
                "ceiling_violations": ceiling_violations or [],
                "private_channel_violations": private_channel_violations or [],
            },
        )


class WorkflowStateError(WorkflowError):
    def __init__(self, message: str, *, code: str = "invalid_workflow_state") -> None:
        super().__init__(message, status_code=409, code=code)


def _spec_counts(spec: WorkflowSpec) -> WorkflowCounts:
    return WorkflowCounts(
        rooms=len(spec.rooms),
        agents=sum(len(r.agents) for r in spec.rooms),
        skills=sum(len(r.skills) for r in spec.rooms),
        handoffs=len(spec.handoffs),
    )


def _tier_exceeds_ceiling(tier: ConnectorTier, ceiling: str) -> bool:
    return ceiling == "read" and tier in ("write", "destructive")


def _active_connector_tiers(spec: WorkflowSpec) -> dict[str, set[ConnectorTier]]:
    """Map every referenced non-off connector slug to the tiers requested across rooms."""
    tiers: dict[str, set[ConnectorTier]] = {}
    for room in spec.rooms:
        for conn in room.connectors:
            if conn.tier == "off":
                continue
            tiers.setdefault(conn.service, set()).add(conn.tier)
    return tiers


def _room_trigger_configs(room: WorkflowRoomSpec) -> list[RoomTriggerConfig]:
    return [
        RoomTriggerConfig(
            kind=t.kind,
            pattern=t.pattern,
            emojis=tuple(t.emojis),
            cron=t.cron,
            timezone=t.timezone,
            label=t.label,
        )
        for t in room.triggers
    ]


def _handoff_trigger_configs(
    spec: WorkflowSpec, room_key: str
) -> list[HandoffTriggerConfig]:
    return [
        HandoffTriggerConfig(
            from_room=h.from_room,
            to_room=h.to_room,
            label=h.label,
            deterministic_reactions=tuple(h.deterministic_reactions),
        )
        for h in spec.handoffs
        if h.from_room == room_key and h.deterministic_reactions
    ]


def _room_workflow_metadata(
    room: WorkflowRoomSpec, spec: WorkflowSpec
) -> dict[str, Any]:
    return {
        WORKFLOW_ROOM_KEY_META: room.key,
        WORKFLOW_TRIGGERS_META: [t.model_dump(mode="json") for t in room.triggers],
        WORKFLOW_HANDOFFS_META: [
            h.model_dump(mode="json") for h in spec.handoffs if h.from_room == room.key
        ],
    }


def _sanitize_group_name(title: str) -> str:
    # `RoomGroupStore` reserves `/` as the group path separator.
    cleaned = title.replace("/", "-").strip()
    return cleaned or "Workflow"


class WorkflowService:
    """Orchestrates Spotlight Canvas workflow lifecycle, sandbox rooms, and promotion."""

    def __init__(
        self,
        *,
        workflow_store: WorkflowDraftStore,
        room_store: RoomStore,
        room_group_store: RoomGroupStore,
        room_link_store: RoomLinkStore,
        room_service: RoomService,
        message_store: MessageStore,
        retention_store: RetentionStore,
        service_connection_store: ServiceConnectionStore,
        template_store: TemplateStore,
        message_router: MessageRouter,
        user_changes: UserChangePublisher | None = None,
        catalog: Mapping[str, CatalogConnection] = CATALOG,
        max_active_sandboxes: int = MAX_ACTIVE_SANDBOX_WORKFLOWS_PER_USER,
        id_server_name: str = "switch.local",
    ) -> None:
        self._workflows = workflow_store
        self._rooms = room_store
        self._groups = room_group_store
        self._links = room_link_store
        self._room_service = room_service
        self._messages = message_store
        self._retention = retention_store
        self._connections = service_connection_store
        self._templates = template_store
        self._router = message_router
        self._user_changes = user_changes
        self._catalog = catalog
        self._max_active_sandboxes = max_active_sandboxes
        self._id_server_name = id_server_name

    # ── Read / List ──────────────────────────────────────────────────────────

    async def list_workflows(
        self,
        session: AsyncSession,
        *,
        user: User,
        include_archived: bool = False,
    ) -> list[WorkflowSummaryView]:
        rows = await self._workflows.list_for_owner(
            session, user.id, include_archived=include_archived
        )
        if not rows:
            return []
        workflow_ids = [r.id for r in rows]
        room_rows = (
            await session.execute(
                select(Room, CollaborationBridge.type)
                .outerjoin(
                    CollaborationBridge,
                    (CollaborationBridge.tenant_id == Room.tenant_id)
                    & (CollaborationBridge.id == Room.bridge_id),
                )
                .where(
                    Room.tenant_id == require_tenant_id(),
                    Room.workflow_id.in_(workflow_ids),
                )
            )
        ).all()
        rooms_by_id: dict[str, tuple[Room, str | None]] = {
            room.id: (room, bridge_type) for room, bridge_type in room_rows
        }
        return [self._summary_view(row, rooms_by_id=rooms_by_id) for row in rows]

    async def list_saved_workflow_templates(
        self,
        session: AsyncSession,
        *,
        user: User,
    ) -> list[WorkflowStarterView]:
        """Return workspace templates that carry a lossless `workflow_spec`."""
        stmt = (
            select(Template)
            .where(
                Template.tenant_id == require_tenant_id(),
                or_(
                    Template.owner_id == user.id,
                    Template.read_visibility == "public",
                ),
                Template.content.contains(WORKFLOW_SPEC_COMMENT_PREFIX),
            )
            .order_by(Template.updated_at.desc())
            .limit(40)
        )
        rows = (await session.execute(stmt)).scalars().all()
        starters: list[WorkflowStarterView] = []
        for tmpl in rows:
            spec = extract_workflow_spec_from_template(tmpl.content)
            if spec is None or not spec.rooms:
                continue
            logos: list[str] = []
            for room in spec.rooms:
                for conn in room.connectors:
                    if conn.tier != "off" and conn.service not in logos:
                        logos.append(conn.service)
            first_room = spec.rooms[0]
            starters.append(
                WorkflowStarterView(
                    id=f"template:{tmpl.id}",
                    title=tmpl.name,
                    subtitle=(
                        tmpl.description
                        or spec.description
                        or f"Saved workflow template ({len(spec.rooms)} "
                        f"{'room' if len(spec.rooms) == 1 else 'rooms'})"
                    ),
                    logos=logos,
                    source="template",
                    template_id=tmpl.id,
                    sample_event=WorkflowStarterSampleEvent(
                        room_key=first_room.key,
                        label=f"Test {first_room.name}",
                        body=f"Sample event for {first_room.name}.",
                    ),
                    spec=spec.model_copy(update={"title": tmpl.name}),
                )
            )
        return starters

    async def get_workflow(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
    ) -> WorkflowDetailView:
        draft = await self._require_owned(session, workflow_id, user.id)
        return await self._detail_view(session, draft, user.id)

    # ── Create Draft ─────────────────────────────────────────────────────────

    async def create_draft(
        self,
        session: AsyncSession,
        *,
        user: User,
        spec: WorkflowSpec,
        source_template_id: str | None = None,
        is_admin: bool = False,
        is_operator: bool = False,
    ) -> WorkflowDetailView:
        await self._lock_user_quota(session, user.id)
        active_count = await self._workflows.count_active_sandboxes(session, user.id)
        if active_count >= self._max_active_sandboxes:
            raise WorkflowQuotaExceededError(self._max_active_sandboxes)

        self._validate_catalog_services(spec)
        await self._check_connected_ceilings(session, user.id, spec)

        # Strip any caller-supplied room_ids on fresh draft creation.
        clean_spec = spec.model_copy(
            update={
                "rooms": [
                    room.model_copy(update={"room_id": None}) for room in spec.rooms
                ]
            }
        )
        compiled_yaml = compile_workflow_to_template_v2(clean_spec)
        draft_id = str(uuid.uuid4())
        group_id: str | None = None
        if len(clean_spec.rooms) > 1:
            group = await self._create_group_unique(
                session, clean_spec.title, draft_id, clean_spec.description or None
            )
            group_id = group.id

        draft = WorkflowDraft(
            id=draft_id,
            owner_id=user.id,
            title=clean_spec.title,
            lifecycle="draft",
            revision=1,
            parent_workflow_id=None,
            source_template_id=source_template_id,
            spec_json=clean_spec.model_dump(mode="json"),
            compiled_yaml=compiled_yaml,
            group_id=group_id,
        )
        await self._workflows.create(session, draft)
        # Commit so `RoomService.create_room` (which uses its own session) sees
        # the workflow & group rows for composite foreign key checks.
        await session.commit()

        bound_rooms: list[WorkflowRoomSpec] = []
        room_ids_by_key: dict[str, str] = {}
        for room_spec in clean_spec.rooms:
            created_room = await self._spawn_workflow_room(
                session,
                workflow_id=draft_id,
                room_spec=room_spec,
                spec=clean_spec,
                group_id=group_id,
                is_sandbox=True,
                user=user,
                is_admin=is_admin,
                is_operator=is_operator,
            )
            room_ids_by_key[room_spec.key] = created_room.id
            bound_rooms.append(
                room_spec.model_copy(update={"room_id": created_room.id})
            )

        final_spec = clean_spec.model_copy(update={"rooms": bound_rooms})
        final_yaml = compile_workflow_to_template_v2(final_spec)
        await self._reconcile_links(session, room_ids_by_key, final_spec)
        await session.execute(
            update(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == require_tenant_id(),
                WorkflowDraft.id == draft_id,
            )
            .values(
                spec_json=final_spec.model_dump(mode="json"),
                compiled_yaml=final_yaml,
            )
        )
        await session.commit()

        refreshed = await self._require_owned(session, draft_id, user.id)
        self._publish_change(require_tenant_id(), user.id)
        return await self._detail_view(session, refreshed, user.id)

    # ── Mutate Spec (Optimistic Locking) ─────────────────────────────────────

    async def update_spec(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
        expected_revision: int,
        patch: WorkflowSpecPatch,
        is_admin: bool = False,
        is_operator: bool = False,
        broker: Any = None,
        management: Any = None,
        protocol: Any = None,
    ) -> WorkflowDetailView:
        draft = await self._require_owned(session, workflow_id, user.id)
        if draft.lifecycle == "archived":
            raise WorkflowStateError(
                "Archived workflows are read-only and cannot be modified."
            )
        if draft.revision != expected_revision:
            raise WorkflowRevisionConflictError(
                workflow_id, expected_revision, draft.revision
            )

        current_spec = WorkflowSpec.model_validate(draft.spec_json)
        existing_room_ids = {
            r.key: r.room_id for r in current_spec.rooms if r.room_id is not None
        }

        merged_rooms = current_spec.rooms
        if patch.rooms is not None:
            merged_rooms = [
                room.model_copy(update={"room_id": existing_room_ids.get(room.key)})
                for room in patch.rooms
            ]

        updated_spec = WorkflowSpec(
            title=patch.title if patch.title is not None else current_spec.title,
            description=(
                patch.description
                if patch.description is not None
                else current_spec.description
            ),
            params=patch.params if patch.params is not None else current_spec.params,
            rooms=merged_rooms,
            handoffs=(
                patch.handoffs if patch.handoffs is not None else current_spec.handoffs
            ),
            buddy_room_id=(
                patch.buddy_room_id
                if patch.buddy_room_id is not None
                else current_spec.buddy_room_id
            ),
            verification_scenarios=(
                patch.verification_scenarios
                if patch.verification_scenarios is not None
                else current_spec.verification_scenarios
            ),
        )

        self._validate_catalog_services(updated_spec)
        await self._check_connected_ceilings(session, user.id, updated_spec)

        # If this is a live workflow, forbid adding unconnected active connectors
        # directly on live without connecting them first.
        if draft.lifecycle == "live":
            await self._require_all_connectors_active(session, user.id, updated_spec)

        # Ensure a RoomGroup exists when growing from 1 to 2+ rooms.
        group_id = draft.group_id
        set_group_id = False
        if len(updated_spec.rooms) > 1 and group_id is None:
            group = await self._create_group_unique(
                session, updated_spec.title, draft.id, updated_spec.description or None
            )
            group_id = group.id
            set_group_id = True
            await session.flush()

        is_sandbox = draft.lifecycle != "live"

        # Atomically claim the revision bump BEFORE spawning side-effect rooms
        # so two concurrent writers cannot both spawn duplicate rooms.
        provisional_yaml = compile_workflow_to_template_v2(updated_spec)
        try:
            draft = await self._workflows.update_with_revision(
                session,
                workflow_id,
                expected_revision=expected_revision,
                title=updated_spec.title,
                spec_json=updated_spec.model_dump(mode="json"),
                compiled_yaml=provisional_yaml,
                group_id=group_id,
                set_group_id=set_group_id,
            )
        except WorkflowRevisionConflict as exc:
            raise WorkflowRevisionConflictError(
                exc.workflow_id, exc.expected, exc.actual
            ) from exc
        await session.commit()

        # Reconcile rooms (create new, update existing, archive removed).
        reconciled_rooms, room_ids_by_key = await self._reconcile_rooms(
            session,
            workflow_id=draft.id,
            spec=updated_spec,
            existing_room_ids=existing_room_ids,
            group_id=group_id,
            is_sandbox=is_sandbox,
            user=user,
            is_admin=is_admin,
            is_operator=is_operator,
        )

        final_spec = updated_spec.model_copy(update={"rooms": reconciled_rooms})
        final_yaml = compile_workflow_to_template_v2(final_spec)
        await self._reconcile_links(session, room_ids_by_key, final_spec)
        await self._persist_reconciled_spec(
            session,
            workflow_id=draft.id,
            claimed_revision=draft.revision,
            final_spec=final_spec,
            final_yaml=final_yaml,
            room_ids_by_key=room_ids_by_key,
        )
        if not is_sandbox:
            await self._sync_room_schedules(
                session,
                spec=final_spec,
                room_ids=list(room_ids_by_key.values()),
                user=user,
                active=True,
            )
        await session.commit()

        if is_sandbox and patch.rooms is not None:
            keep_declared_by_room = {
                r.key: {a.name.lower() for a in r.agents} for r in final_spec.rooms
            }
            await self._cleanup_workflow_agents(
                session,
                workflow_id=draft.id,
                user=user,
                broker=broker,
                management=management,
                protocol=protocol,
                keep_declared_by_room=keep_declared_by_room,
                sandbox_only=True,
            )

        if management is not None and protocol is not None:
            await self._refresh_workflow_agents(
                session,
                workflow_id=draft.id,
                spec=final_spec,
                is_sandbox=is_sandbox,
                room_ids_by_key=room_ids_by_key,
                user=user,
                management=management,
                protocol=protocol,
                broker=broker,
            )
        elif broker is not None:
            for rspec in final_spec.rooms:
                await self._sync_room_agent_grants(
                    session, room_spec=rspec, user=user, broker=broker
                )
            await session.commit()

        refreshed = await self._require_owned(session, draft.id, user.id)
        self._publish_change(require_tenant_id(), user.id)
        return await self._detail_view(session, refreshed, user.id)

    # ── Set Per-Room Connector Tier ──────────────────────────────────────────

    async def set_connector(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
        room_key: str,
        service: str,
        tier: ConnectorTier,
        scope: str | None = None,
        expected_revision: int | None = None,
        broker: Any = None,
    ) -> WorkflowDetailView:
        draft = await self._require_owned(session, workflow_id, user.id)
        if draft.lifecycle == "archived":
            raise WorkflowStateError(
                "Archived workflows are read-only and cannot be modified."
            )
        if service not in self._catalog:
            raise WorkflowValidationError(
                f"Unknown connector service {service!r}.",
                code="unknown_connector",
            )

        target_revision = (
            expected_revision if expected_revision is not None else draft.revision
        )
        if draft.revision != target_revision:
            raise WorkflowRevisionConflictError(
                workflow_id, target_revision, draft.revision
            )

        # Enforce connect-level ceiling when user has an active connection.
        conn = await self._connections.get_connection(session, user.id, service)
        if conn is not None and conn.status == "active":
            if _tier_exceeds_ceiling(tier, conn.consent):
                raise WorkflowCeilingExceededError(service, tier, conn.consent)
        elif draft.lifecycle == "live" and tier != "off":
            raise WorkflowPromoteBlockedError(
                f"Cannot enable unconnected service '{service}' on a live workflow.",
                missing_connectors=[service],
            )

        spec = WorkflowSpec.model_validate(draft.spec_json)
        matched_room = False
        new_rooms: list[WorkflowRoomSpec] = []
        for room in spec.rooms:
            if room.key != room_key:
                new_rooms.append(room)
                continue
            matched_room = True
            updated_connectors: list[WorkflowConnectorSpec] = []
            replaced = False
            for existing in room.connectors:
                if existing.service == service:
                    next_scope = (
                        None
                        if scope == ""
                        else (scope if scope is not None else existing.scope)
                    )
                    updated_connectors.append(
                        WorkflowConnectorSpec(
                            service=service,
                            tier=tier,
                            scope=next_scope,
                        )
                    )
                    replaced = True
                else:
                    updated_connectors.append(existing)
            if not replaced:
                updated_connectors.append(
                    WorkflowConnectorSpec(
                        service=service,
                        tier=tier,
                        scope=None if scope == "" else scope,
                    )
                )
            new_rooms.append(room.model_copy(update={"connectors": updated_connectors}))

        if not matched_room:
            raise WorkflowValidationError(
                f"Room key {room_key!r} does not exist in workflow {workflow_id}.",
                code="room_key_not_found",
            )

        new_spec = spec.model_copy(update={"rooms": new_rooms})
        compiled_yaml = compile_workflow_to_template_v2(new_spec)
        try:
            draft = await self._workflows.update_with_revision(
                session,
                workflow_id,
                expected_revision=target_revision,
                spec_json=new_spec.model_dump(mode="json"),
                compiled_yaml=compiled_yaml,
            )
        except WorkflowRevisionConflict as exc:
            raise WorkflowRevisionConflictError(
                exc.workflow_id, exc.expected, exc.actual
            ) from exc
        await session.commit()

        # Keep Room.instructions and any live provisioned agents' ServiceGrants synced.
        room_ids_by_key = {
            r.key: r.room_id for r in new_spec.rooms if r.room_id is not None
        }
        updated_room = next((r for r in new_spec.rooms if r.key == room_key), None)
        if updated_room is not None and updated_room.room_id is not None:
            await session.execute(
                update(Room)
                .where(
                    Room.tenant_id == require_tenant_id(),
                    Room.id == updated_room.room_id,
                )
                .values(
                    instructions=_compile_room_instructions(
                        updated_room,
                        new_spec,
                        is_sandbox=draft.lifecycle != "live",
                        room_ids_by_key=room_ids_by_key,
                    )
                )
            )
            if broker is not None:
                await self._sync_room_agent_grants(
                    session, room_spec=updated_room, user=user, broker=broker
                )
            await session.commit()

        self._publish_change(require_tenant_id(), user.id)
        return await self._detail_view(session, draft, user.id)

    # ── Inject Sample Sandbox Event ──────────────────────────────────────────

    async def inject_sandbox_event(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
        room_key: str,
        body: str,
        reaction: str | None = None,
        deduplicator: TriggerDeduplicator | None = None,
    ) -> SandboxEventResult:
        draft = await self._require_owned(session, workflow_id, user.id)
        if draft.lifecycle not in ("draft", "sandbox_fork"):
            raise WorkflowStateError(
                "Sample sandbox events can only be injected into a draft or sandbox fork."
            )

        spec = WorkflowSpec.model_validate(draft.spec_json)
        room_spec = next((r for r in spec.rooms if r.key == room_key), None)
        if room_spec is None or room_spec.room_id is None:
            raise WorkflowValidationError(
                f"Room key {room_key!r} does not exist in workflow {workflow_id}.",
                code="room_key_not_found",
            )

        room = await self._rooms.get(session, room_spec.room_id)
        if room is None:
            raise WorkflowStateError(f"Backing room {room_spec.room_id} is missing.")
        if not room.is_sandbox:
            raise WorkflowLiveRoomSweepError(workflow_id)

        trimmed = body.strip()
        if not trimmed:
            raise WorkflowValidationError("Sandbox event body must not be empty.")

        marked_body = (
            trimmed
            if trimmed.startswith("[SANDBOX SAMPLE EVENT]")
            else f"[SANDBOX SAMPLE EVENT] {trimmed}"
        )
        content: dict[str, Any] = {
            "msgtype": "m.text",
            "body": marked_body,
            SANDBOX_SAMPLE_EVENT_KEY: True,
            "workflow_id": workflow_id,
            "workflow_room_key": room_key,
        }
        event_id = new_event_id()
        tenant_id = require_tenant_id()
        member_client = await self._ensure_member_client(session, user)
        sender_name = user.name or user.email

        msg = message_row(
            room_id=room.id,
            event_id=event_id,
            sender_id=member_client.transport_user_id,
            sender_client_id=member_client.id,
            sender_name=sender_name,
            event_type=MESSAGE_EVENT_TYPE,
            content=content,
            client_txn_id=None,
        )
        routed = await self._router.store(
            session,
            tenant_id=tenant_id,
            room_id=room.id,
            transport_room_id=room.transport_room_id,
            message=msg,
            attachments=[],
        )
        await session.commit()
        routed.committed()

        triggers = _room_trigger_configs(room_spec)
        handoffs = _handoff_trigger_configs(spec, room_key)
        matched_triggers = [
            TriggerMatchView(
                kind=m.kind,
                pattern=m.pattern,
                url=m.url,
                reaction=m.reaction,
                groups=dict(m.groups),
                dedupe_key=m.dedupe_key,
            )
            for m in evaluate_message_triggers(
                room_id=room.id,
                body=trimmed,
                triggers=triggers,
                sender_kind="human",
                content=content,
                deduplicator=deduplicator,
            )
        ]
        matched_handoffs: list[HandoffTriggerMatchView] = []
        if reaction:
            rx_triggers, rx_handoffs = evaluate_reaction_triggers(
                room_id=room.id,
                message_ref=event_id,
                raw_reaction=reaction,
                added=True,
                triggers=triggers,
                handoffs=handoffs,
                sender_kind="human",
                deduplicator=deduplicator,
            )
            matched_triggers.extend(
                TriggerMatchView(
                    kind=m.kind,
                    pattern=m.pattern,
                    url=m.url,
                    reaction=m.reaction,
                    groups=dict(m.groups),
                    dedupe_key=m.dedupe_key,
                )
                for m in rx_triggers
            )
            matched_handoffs.extend(
                HandoffTriggerMatchView(
                    from_room=h.from_room,
                    to_room=h.to_room,
                    label=h.label,
                    reaction=h.reaction,
                    dedupe_key=h.dedupe_key,
                )
                for h in rx_handoffs
            )

        return SandboxEventResult(
            workflow_id=workflow_id,
            room_key=room_key,
            room_id=room.id,
            message_id=msg.id,
            event_id=event_id,
            seq=routed.seq,
            matched_triggers=matched_triggers,
            matched_handoffs=matched_handoffs,
        )

    # ── Sweep Sandbox ────────────────────────────────────────────────────────

    async def sweep_sandbox(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
    ) -> SandboxSweepResult:
        draft = await self._lock_owned(session, workflow_id, user.id)
        if draft.lifecycle == "live":
            raise WorkflowLiveRoomSweepError(workflow_id)

        rooms = await self._workflows.list_workflow_rooms(session, draft.id)
        if any(not room.is_sandbox for room in rooms):
            raise WorkflowLiveRoomSweepError(workflow_id)

        rooms_swept, total_deleted = await self._sweep_rooms_in_tx(
            session, rooms, workflow_id=workflow_id
        )
        await session.commit()
        return SandboxSweepResult(
            workflow_id=workflow_id,
            rooms_swept=rooms_swept,
            messages_deleted=total_deleted,
        )

    # ── Promote (Clean up & Go Live) ─────────────────────────────────────────

    async def promote(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
        channel_bindings: Mapping[str, RoomChannelBinding] | None = None,
        save_as_template: bool = False,
        template_name: str | None = None,
        expected_revision: int | None = None,
        is_operator: bool = False,
        broker: Any = None,
        management: Any = None,
        protocol: Any = None,
    ) -> WorkflowPromoteResult:
        draft = await self._lock_owned(session, workflow_id, user.id)
        if draft.lifecycle != "draft":
            raise WorkflowStateError(
                f"Only draft workflows can be promoted to live (current lifecycle: {draft.lifecycle})."
            )
        target_revision = (
            expected_revision if expected_revision is not None else draft.revision
        )
        if draft.revision != target_revision:
            raise WorkflowRevisionConflictError(
                workflow_id, target_revision, draft.revision
            )

        spec = WorkflowSpec.model_validate(draft.spec_json)
        bindings = dict(channel_bindings or {})

        # Validate unknown room keys in channel_bindings.
        valid_keys = {r.key for r in spec.rooms}
        unknown_keys = sorted(set(bindings) - valid_keys)
        if unknown_keys:
            raise WorkflowValidationError(
                f"channel_bindings references unknown room key(s): {', '.join(unknown_keys)}.",
                code="unknown_room_key",
            )

        # Gate 1: All active connectors must be connected & within ceilings.
        await self._require_all_connectors_active(session, user.id, spec)

        # Gate 2: Enforce `require_private` rooms refuse public channels.
        private_violations = [
            room.key
            for room in spec.rooms
            if room.require_private
            and room.key in bindings
            and bindings[room.key].channel_type != "channel_private"
        ]
        if private_violations:
            raise WorkflowPromoteBlockedError(
                "Private-only workflow rooms cannot be bound to public channels.",
                private_channel_violations=private_violations,
            )

        # Gate 3: Pre-flight validate all requested messaging channel bindings
        # BEFORE touching external bridges, sweeping sandbox history, or
        # committing `lifecycle="live"`.
        await self._preflight_channel_bindings(
            spec=spec,
            bindings=bindings,
            acting_user_id=user.id,
            acting_is_operator=is_operator,
        )

        # Pre-validate optional template name BEFORE binding external channels
        # so a duplicate template name fails cleanly without touching Slack/Discord.
        resolved_template_name: str | None = None
        if save_as_template:
            resolved_template_name = (template_name or spec.title).strip()
            if not resolved_template_name:
                raise WorkflowValidationError("Template name must not be empty.")
            existing_tmpl = (
                await session.execute(
                    select(Template.id)
                    .where(
                        Template.tenant_id == require_tenant_id(),
                        func.lower(Template.name) == resolved_template_name.lower(),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if existing_tmpl is not None:
                raise WorkflowStateError(
                    f"A template named {resolved_template_name!r} already exists.",
                    code="template_name_taken",
                )

        # Record each sandbox room's current max message `seq` BEFORE external
        # channel binding starts so Step 2 sweeps strictly pre-promote sandbox
        # history (`seq <= max_sandbox_seq`) and can never delete a live message
        # arriving on Slack/Discord during multi-room channel linking.
        tenant_id = require_tenant_id()
        pre_promote_rooms = await self._workflows.list_workflow_rooms(session, draft.id)
        max_sandbox_seq_by_room: dict[str, int] = {}
        for r in pre_promote_rooms:
            if not r.is_sandbox:
                continue
            max_seq = (
                await session.execute(
                    select(func.max(Message.seq)).where(
                        Message.tenant_id == tenant_id,
                        Message.room_id == r.id,
                    )
                )
            ).scalar_one_or_none()
            max_sandbox_seq_by_room[r.id] = int(max_seq) if max_seq is not None else 0

        # Step 1..5: Execute external messaging channel bindings, then sweep
        # pre-promote sandbox history and commit `lifecycle="live"`. If ANY step
        # fails after linking one or more external channels, roll back DB and
        # compensate already-linked rooms so Go Live stays safely retryable.
        linked_room_ids: list[str] = []
        saved_template_id: str | None = None
        try:
            if bindings:
                await session.rollback()
                for room_spec in spec.rooms:
                    binding = bindings.get(room_spec.key)
                    if binding is None or room_spec.room_id is None:
                        continue
                    await self._room_service.link_bridge_to_room(
                        room_spec.room_id,
                        binding.bridge_id,
                        binding.channel_type,
                        binding.external_channel_id,
                        acting_user_id=user.id,
                        acting_is_operator=is_operator,
                    )
                    linked_room_ids.append(room_spec.room_id)
                # Re-lock draft after external bridge binding completes and confirm
                # lifecycle/revision did not change concurrently.
                draft = await self._lock_owned(session, workflow_id, user.id)
                if draft.lifecycle != "draft":
                    raise WorkflowStateError(
                        f"Only draft workflows can be promoted to live (current lifecycle: {draft.lifecycle})."
                    )
                if draft.revision != target_revision:
                    raise WorkflowRevisionConflictError(
                        workflow_id, target_revision, draft.revision
                    )

            rooms = await self._workflows.list_workflow_rooms(session, draft.id)
            rooms_by_id = {room.id: room for room in rooms}

            # Step 2: Sweep strictly pre-promote sandbox messages atomically.
            _, messages_swept = await self._sweep_rooms_in_tx(
                session,
                [r for r in rooms if r.is_sandbox],
                workflow_id=draft.id,
                max_seq_by_room=max_sandbox_seq_by_room,
            )

            # Step 3: Flip rooms in-place (`is_sandbox=False`), enforce private visibility,
            # and update room instructions to Live mode.
            require_private_room_ids = {
                r.room_id
                for r in spec.rooms
                if r.require_private and r.room_id is not None
            }
            room_ids_by_key = {
                r.key: r.room_id for r in spec.rooms if r.room_id is not None
            }
            spec_by_room_id = {
                r.room_id: r for r in spec.rooms if r.room_id is not None
            }
            for room in rooms:
                values: dict[str, Any] = {"is_sandbox": False}
                if room.id in require_private_room_ids:
                    values["read_visibility"] = "private"
                if room.id in spec_by_room_id:
                    values["instructions"] = _compile_room_instructions(
                        spec_by_room_id[room.id],
                        spec,
                        is_sandbox=False,
                        room_ids_by_key=room_ids_by_key,
                    )
                await session.execute(
                    update(Room)
                    .where(
                        Room.tenant_id == tenant_id,
                        Room.id == room.id,
                    )
                    .values(**values)
                )

            # Step 3b: Graduate workflow-owned agents' `is_sandbox` metadata in the
            # SAME transaction as `Room.is_sandbox=False` and `lifecycle="live"`.
            owned_agents = (
                (
                    await session.execute(
                        select(Agent).where(
                            Agent.tenant_id == tenant_id,
                            Agent.owner_id == user.id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for agent in owned_agents:
                md = dict(agent.metadata_) if isinstance(agent.metadata_, dict) else {}
                owner_meta = md.get(WORKFLOW_OWNER_META)
                if (
                    isinstance(owner_meta, dict)
                    and owner_meta.get("workflow_id") == draft.id
                ):
                    md[WORKFLOW_OWNER_META] = {
                        **owner_meta,
                        "is_sandbox": False,
                        "workflow_title": spec.title,
                    }
                    await session.execute(
                        update(Agent)
                        .where(Agent.tenant_id == tenant_id, Agent.id == agent.id)
                        .values(metadata_=md)
                    )

            # Step 4: Transition workflow lifecycle to `live` atomically and sync
            # recurring workflow schedule triggers into `room_schedules`.
            try:
                draft = await self._workflows.update_with_revision(
                    session,
                    draft.id,
                    expected_revision=target_revision,
                    lifecycle="live",
                )
            except WorkflowRevisionConflict as exc:
                raise WorkflowRevisionConflictError(
                    exc.workflow_id, exc.expected, exc.actual
                ) from exc

            await self._sync_room_schedules(
                session,
                spec=spec,
                room_ids=[r.id for r in rooms],
                user=user,
                active=True,
            )

            # Optional Step 5: Save reusable Template v2 YAML (private by default so
            # private instructions and connector scopes are not disclosed workspace-wide).
            if save_as_template and resolved_template_name is not None:
                tmpl = Template(
                    owner_id=user.id,
                    name=resolved_template_name,
                    description=spec.description or f"Workflow template for {spec.title}",
                    kind=template_kind(draft.compiled_yaml),
                    read_visibility="private",
                    write_visibility="private",
                    content=draft.compiled_yaml,
                )
                try:
                    saved = await self._templates.create(session, tmpl)
                except TemplateNameTaken as exc:
                    raise WorkflowStateError(
                        str(exc), code="template_name_taken"
                    ) from exc
                saved_template_id = saved.id

            await session.commit()
        except Exception:
            await session.rollback()
            for linked_id in reversed(linked_room_ids):
                try:
                    await self._room_service.unlink_bridge_from_room(linked_id)
                except Exception as unlink_exc:
                    logger.warning(
                        "Failed compensating bridge link on room %s after promote failure: %s",
                        linked_id,
                        unlink_exc,
                    )
            raise

        # Step 6: Refresh live `AGENT.md` instructions and sync live `ServiceGrant`s.
        await self._refresh_workflow_agents(
            session,
            workflow_id=draft.id,
            spec=spec,
            is_sandbox=False,
            room_ids_by_key=room_ids_by_key,
            user=user,
            management=management,
            protocol=protocol,
            broker=broker,
        )
        # If the user promoted directly from the Board without starting agents
        # in Sandbox first, best-effort provision live agents on their online device.
        if management is not None and protocol is not None:
            any_empty_room = False
            for rspec in spec.rooms:
                if not rspec.room_id or not rspec.agents:
                    continue
                member_count = (
                    await session.execute(
                        select(func.count())
                        .select_from(room_agents)
                        .where(
                            room_agents.c.tenant_id == require_tenant_id(),
                            room_agents.c.room_id == rspec.room_id,
                        )
                    )
                ).scalar_one()
                if member_count == 0:
                    any_empty_room = True
                    break
            if any_empty_room:
                try:
                    await self.provision_sandbox_agents(
                        session,
                        workflow_id=draft.id,
                        user=user,
                        management=management,
                        protocol=protocol,
                        broker=broker,
                    )
                    # Re-sync schedules now that live agents have joined the rooms.
                    await self._sync_room_schedules(
                        session,
                        spec=spec,
                        room_ids=[r.id for r in rooms],
                        user=user,
                        active=True,
                    )
                    await session.commit()
                except WorkflowError as exc:
                    logger.info(
                        "Promote skipped auto-provisioning live agents for workflow %s: %s",
                        draft.id,
                        exc.message,
                    )

        # Step 6: Post each room's `kickoff` message as the first live message.
        kickoffs_posted: dict[str, str] = {}
        tenant_id = require_tenant_id()
        member_client = await self._ensure_member_client(session, user)
        sender_name = user.name or user.email
        for room_spec in spec.rooms:
            if not room_spec.kickoff or room_spec.room_id is None:
                continue
            target_room = rooms_by_id.get(room_spec.room_id)
            if target_room is None:
                continue
            event_id = new_event_id()
            kickoff_msg = message_row(
                room_id=target_room.id,
                event_id=event_id,
                sender_id=member_client.transport_user_id,
                sender_client_id=member_client.id,
                sender_name=sender_name,
                event_type=MESSAGE_EVENT_TYPE,
                content={
                    "msgtype": "m.text",
                    "body": room_spec.kickoff,
                    WORKFLOW_KICKOFF_KEY: True,
                    "workflow_id": draft.id,
                    "workflow_room_key": room_spec.key,
                },
                client_txn_id=None,
            )
            routed = await self._router.store(
                session,
                tenant_id=tenant_id,
                room_id=target_room.id,
                transport_room_id=target_room.transport_room_id,
                message=kickoff_msg,
                attachments=[],
            )
            await session.commit()
            routed.committed()
            kickoffs_posted[room_spec.key] = kickoff_msg.id

        refreshed = await self._require_owned(session, draft.id, user.id)
        self._publish_change(tenant_id, user.id)
        detail = await self._detail_view(session, refreshed, user.id)
        return WorkflowPromoteResult(
            workflow=detail,
            messages_swept=messages_swept,
            kickoffs_posted=kickoffs_posted,
            saved_template_id=saved_template_id,
        )

    # ── Fork Live -> Sandbox & Apply Back to Live ────────────────────────────

    async def fork_sandbox(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
        is_admin: bool = False,
        is_operator: bool = False,
    ) -> WorkflowDetailView:
        parent = await self._require_owned(session, workflow_id, user.id)
        if parent.lifecycle != "live":
            raise WorkflowStateError(
                "Only live workflows can be forked into a sandbox."
            )

        await self._lock_user_quota(session, user.id)
        active_count = await self._workflows.count_active_sandboxes(session, user.id)
        if active_count >= self._max_active_sandboxes:
            raise WorkflowQuotaExceededError(self._max_active_sandboxes)

        source_spec = WorkflowSpec.model_validate(parent.spec_json)
        cloned_spec = source_spec.model_copy(
            update={
                "rooms": [
                    room.model_copy(update={"room_id": None})
                    for room in source_spec.rooms
                ]
            }
        )
        compiled_yaml = compile_workflow_to_template_v2(cloned_spec)
        fork_id = str(uuid.uuid4())
        group_id: str | None = None
        if len(cloned_spec.rooms) > 1:
            group = await self._create_group_unique(
                session,
                f"{cloned_spec.title} (Sandbox)",
                fork_id,
                cloned_spec.description or None,
            )
            group_id = group.id

        fork = WorkflowDraft(
            id=fork_id,
            owner_id=user.id,
            title=cloned_spec.title,
            lifecycle="sandbox_fork",
            revision=1,
            parent_workflow_id=parent.id,
            source_template_id=parent.source_template_id,
            spec_json=cloned_spec.model_dump(mode="json"),
            compiled_yaml=compiled_yaml,
            group_id=group_id,
        )
        await self._workflows.create(session, fork)
        await session.commit()

        bound_rooms: list[WorkflowRoomSpec] = []
        room_ids_by_key: dict[str, str] = {}
        for room_spec in cloned_spec.rooms:
            created_room = await self._spawn_workflow_room(
                session,
                workflow_id=fork_id,
                room_spec=room_spec,
                spec=cloned_spec,
                group_id=group_id,
                is_sandbox=True,
                user=user,
                is_admin=is_admin,
                is_operator=is_operator,
            )
            room_ids_by_key[room_spec.key] = created_room.id
            bound_rooms.append(
                room_spec.model_copy(update={"room_id": created_room.id})
            )

        final_spec = cloned_spec.model_copy(update={"rooms": bound_rooms})
        final_yaml = compile_workflow_to_template_v2(final_spec)
        await self._reconcile_links(session, room_ids_by_key, final_spec)
        await session.execute(
            update(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == require_tenant_id(),
                WorkflowDraft.id == fork_id,
            )
            .values(
                spec_json=final_spec.model_dump(mode="json"),
                compiled_yaml=final_yaml,
            )
        )
        await session.commit()

        refreshed = await self._require_owned(session, fork_id, user.id)
        self._publish_change(require_tenant_id(), user.id)
        return await self._detail_view(session, refreshed, user.id)

    async def apply_to_live(
        self,
        session: AsyncSession,
        *,
        fork_workflow_id: str,
        user: User,
        expected_live_revision: int | None = None,
        is_admin: bool = False,
        is_operator: bool = False,
        broker: Any = None,
        management: Any = None,
        protocol: Any = None,
    ) -> WorkflowDetailView:
        fork = await self._lock_owned(session, fork_workflow_id, user.id)
        if fork.lifecycle != "sandbox_fork" or fork.parent_workflow_id is None:
            raise WorkflowStateError(
                "Only a sandbox_fork workflow can be applied back to a live workflow."
            )

        parent = await self._lock_owned(session, fork.parent_workflow_id, user.id)
        if parent.lifecycle != "live":
            raise WorkflowStateError(f"Parent workflow {parent.id} is no longer live.")

        target_live_revision = (
            expected_live_revision
            if expected_live_revision is not None
            else parent.revision
        )
        if parent.revision != target_live_revision:
            raise WorkflowRevisionConflictError(
                parent.id, target_live_revision, parent.revision
            )

        fork_spec = WorkflowSpec.model_validate(fork.spec_json)
        parent_spec = WorkflowSpec.model_validate(parent.spec_json)

        self._validate_catalog_services(fork_spec)
        await self._require_all_connectors_active(session, user.id, fork_spec)

        existing_live_room_ids = {
            r.key: r.room_id for r in parent_spec.rooms if r.room_id is not None
        }
        mapped_rooms = [
            room.model_copy(update={"room_id": existing_live_room_ids.get(room.key)})
            for room in fork_spec.rooms
        ]
        candidate_spec = fork_spec.model_copy(update={"rooms": mapped_rooms})

        group_id = parent.group_id
        set_group_id = False
        if len(candidate_spec.rooms) > 1 and group_id is None:
            group = await self._create_group_unique(
                session,
                candidate_spec.title,
                parent.id,
                candidate_spec.description or None,
            )
            group_id = group.id
            set_group_id = True
            await session.flush()

        provisional_yaml = compile_workflow_to_template_v2(candidate_spec)
        try:
            parent = await self._workflows.update_with_revision(
                session,
                parent.id,
                expected_revision=target_live_revision,
                title=candidate_spec.title,
                spec_json=candidate_spec.model_dump(mode="json"),
                compiled_yaml=provisional_yaml,
                group_id=group_id,
                set_group_id=set_group_id,
            )
        except WorkflowRevisionConflict as exc:
            raise WorkflowRevisionConflictError(
                exc.workflow_id, exc.expected, exc.actual
            ) from exc
        await session.commit()

        reconciled_rooms, live_room_ids_by_key = await self._reconcile_rooms(
            session,
            workflow_id=parent.id,
            spec=candidate_spec,
            existing_room_ids=existing_live_room_ids,
            group_id=group_id,
            is_sandbox=False,
            user=user,
            is_admin=is_admin,
            is_operator=is_operator,
        )
        final_live_spec = candidate_spec.model_copy(update={"rooms": reconciled_rooms})
        final_live_yaml = compile_workflow_to_template_v2(final_live_spec)
        await self._reconcile_links(session, live_room_ids_by_key, final_live_spec)
        await self._persist_reconciled_spec(
            session,
            workflow_id=parent.id,
            claimed_revision=parent.revision,
            final_spec=final_live_spec,
            final_yaml=final_live_yaml,
            room_ids_by_key=live_room_ids_by_key,
        )
        await self._sync_room_schedules(
            session,
            spec=final_live_spec,
            room_ids=list(live_room_ids_by_key.values()),
            user=user,
            active=True,
        )

        # Cleanly sweep and archive the fork's sandbox rooms and mark fork archived.
        fork_rooms = await self._workflows.list_workflow_rooms(session, fork.id)
        sandbox_fork_rooms = [r for r in fork_rooms if r.is_sandbox]
        await self._sweep_rooms_in_tx(
            session, sandbox_fork_rooms, workflow_id=fork.id
        )
        now = datetime.now(UTC)
        for room in sandbox_fork_rooms:
            await session.execute(
                update(Room)
                .where(Room.tenant_id == require_tenant_id(), Room.id == room.id)
                .values(archived_at=now)
            )
        applied_spec_json = dict(fork.spec_json or {})
        applied_spec_json["_applied_to_live"] = True
        fork_updated_id = (
            await session.execute(
                update(WorkflowDraft)
                .where(
                    WorkflowDraft.tenant_id == require_tenant_id(),
                    WorkflowDraft.id == fork.id,
                    WorkflowDraft.lifecycle == "sandbox_fork",
                )
                .values(
                    lifecycle="archived",
                    spec_json=applied_spec_json,
                    updated_at=func.now(),
                )
                .returning(WorkflowDraft.id)
            )
        ).scalar_one_or_none()
        if fork_updated_id is None:
            raise WorkflowStateError(
                "Sandbox fork was already applied or archived concurrently."
            )
        await session.commit()

        # Tear down temporary sandbox agents owned by the fork so they never
        # clutter the user's roster, and refresh the Live parent's agents/grants.
        await self._cleanup_workflow_agents(
            session,
            workflow_id=fork.id,
            user=user,
            broker=broker,
            management=management,
            protocol=protocol,
            sandbox_only=True,
        )
        await self._refresh_workflow_agents(
            session,
            workflow_id=parent.id,
            spec=final_live_spec,
            is_sandbox=False,
            room_ids_by_key=live_room_ids_by_key,
            user=user,
            management=management,
            protocol=protocol,
            broker=broker,
        )

        refreshed = await self._require_owned(session, parent.id, user.id)
        self._publish_change(require_tenant_id(), user.id)
        return await self._detail_view(session, refreshed, user.id)

    # ── Archive / Discard ────────────────────────────────────────────────────

    async def archive_workflow(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
        broker: Any = None,
        management: Any = None,
        protocol: Any = None,
    ) -> WorkflowSummaryView:
        draft = await self._lock_owned(session, workflow_id, user.id)
        if draft.lifecycle == "archived":
            return self._summary_view(draft)
        was_live = draft.lifecycle == "live"

        rooms = await self._workflows.list_workflow_rooms(session, draft.id)
        sandbox_rooms = [r for r in rooms if r.is_sandbox]
        if sandbox_rooms:
            await self._sweep_rooms_in_tx(
                session, sandbox_rooms, workflow_id=draft.id
            )
        now = datetime.now(UTC)
        tenant_id = require_tenant_id()
        spec_for_schedules = WorkflowSpec.model_validate(draft.spec_json)
        await self._sync_room_schedules(
            session,
            spec=spec_for_schedules,
            room_ids=[r.id for r in rooms],
            user=user,
            active=False,
        )
        for room in rooms:
            await session.execute(
                update(Room)
                .where(Room.tenant_id == tenant_id, Room.id == room.id)
                .values(archived_at=now)
            )
        await session.execute(
            update(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == tenant_id,
                WorkflowDraft.id == draft.id,
            )
            .values(
                lifecycle="archived",
                revision=WorkflowDraft.revision + 1,
                updated_at=func.now(),
            )
        )
        await session.commit()
        rooms_changed_fn = getattr(self._room_service, "rooms_changed", None)
        if callable(rooms_changed_fn) and rooms:
            rooms_changed_fn(tenant_id, [r.id for r in rooms])

        # Remove workflow-owned sandbox agents when discarding a draft/fork so
        # deleted drafts never leave behind duplicate orphan agents.
        if not was_live:
            await self._cleanup_workflow_agents(
                session,
                workflow_id=draft.id,
                user=user,
                broker=broker,
                management=management,
                protocol=protocol,
                sandbox_only=True,
            )

        refreshed = await self._require_owned(session, draft.id, user.id)
        self._publish_change(require_tenant_id(), user.id)
        return self._summary_view(refreshed)

    async def delete_archived_workflow(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
        broker: Any = None,
        management: Any = None,
        protocol: Any = None,
    ) -> WorkflowSummaryView:
        """Permanently delete an archived workflow and detach/sweep its sandbox rooms."""
        draft = await self._lock_owned(session, workflow_id, user.id)
        if draft.lifecycle != "archived":
            raise WorkflowStateError(
                "Archive this workflow before deleting it permanently."
            )
        summary = self._summary_view(draft)

        # Clean up any lingering sandbox agents first (commits inside helper).
        await self._cleanup_workflow_agents(
            session,
            workflow_id=draft.id,
            user=user,
            broker=broker,
            management=management,
            protocol=protocol,
            sandbox_only=True,
        )

        # Re-lock and re-verify `lifecycle == "archived"` after cleanup commit
        # so a concurrent `restore_workflow` cannot lose an active workflow.
        draft = await self._lock_owned(session, workflow_id, user.id)
        if draft.lifecycle != "archived":
            raise WorkflowStateError(
                "Workflow was restored concurrently and cannot be permanently deleted."
            )

        rooms = await self._workflows.list_workflow_rooms(session, draft.id)
        sandbox_rooms = [r for r in rooms if r.is_sandbox]
        if sandbox_rooms:
            await self._sweep_rooms_in_tx(
                session, sandbox_rooms, workflow_id=draft.id
            )

        tenant_id = require_tenant_id()
        # Clear any lingering workflow schedules before detaching/deleting.
        await self._sync_room_schedules(
            session,
            spec=WorkflowSpec.model_validate(draft.spec_json),
            room_ids=[r.id for r in rooms],
            user=user,
            active=False,
        )
        bridged_room_ids = [r.id for r in rooms if r.bridge_id is not None]
        # Detach any rooms or child forks pointing to this workflow before deleting it.
        await session.execute(
            update(Room)
            .where(Room.tenant_id == tenant_id, Room.workflow_id == draft.id)
            .values(workflow_id=None)
        )
        await session.execute(
            update(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == tenant_id,
                WorkflowDraft.parent_workflow_id == draft.id,
            )
            .values(parent_workflow_id=None)
        )
        deleted_id = (
            await session.execute(
                delete(WorkflowDraft)
                .where(
                    WorkflowDraft.tenant_id == tenant_id,
                    WorkflowDraft.id == draft.id,
                    WorkflowDraft.lifecycle == "archived",
                )
                .returning(WorkflowDraft.id)
            )
        ).scalar_one_or_none()
        if deleted_id is None:
            raise WorkflowStateError(
                "Workflow was restored concurrently and cannot be permanently deleted."
            )
        await session.commit()
        # Unlink any external Slack/Discord/Mattermost channels that were bound
        # to this deleted workflow so those channels are freed for reuse and do
        # not spam archived-room notices when humans post there.
        for bridged_room_id in bridged_room_ids:
            try:
                await self._room_service.unlink_bridge_from_room(bridged_room_id)
            except Exception as exc:
                logger.warning(
                    "Failed unlinking bridge on room %s after deleting workflow %s: %s",
                    bridged_room_id,
                    draft.id,
                    exc,
                )
        rooms_changed_fn = getattr(self._room_service, "rooms_changed", None)
        if callable(rooms_changed_fn) and rooms:
            rooms_changed_fn(tenant_id, [r.id for r in rooms])
        self._publish_change(tenant_id, user.id)
        return summary

    async def restore_workflow(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
    ) -> WorkflowDetailView:
        """Restore an archived workflow and un-archive its rooms (supports Undo)."""
        draft = await self._lock_owned(session, workflow_id, user.id)
        if draft.lifecycle != "archived":
            return await self._detail_view(session, draft, user.id)

        rooms = await self._workflows.list_workflow_rooms(session, draft.id)
        if draft.parent_workflow_id is not None:
            if isinstance(draft.spec_json, dict) and draft.spec_json.get(
                "_applied_to_live"
            ):
                raise WorkflowStateError(
                    "This sandbox fork was already applied to live and cannot be restored."
                )
            parent = await self._workflows.get(session, draft.parent_workflow_id)
            if parent is None or parent.lifecycle != "live":
                raise WorkflowStateError(
                    "Cannot restore sandbox fork because its parent workflow is no longer live."
                )
            restored_lifecycle: WorkflowLifecycle = "sandbox_fork"
        elif any(not room.is_sandbox for room in rooms):
            restored_lifecycle = "live"
        else:
            restored_lifecycle = "draft"

        if restored_lifecycle in ("draft", "sandbox_fork"):
            await self._lock_user_quota(session, user.id)
            active_count = await self._workflows.count_active_sandboxes(
                session, user.id
            )
            if active_count >= self._max_active_sandboxes:
                raise WorkflowQuotaExceededError(self._max_active_sandboxes)

        spec = WorkflowSpec.model_validate(draft.spec_json)
        spec_room_ids = {r.room_id for r in spec.rooms if r.room_id is not None}
        tenant_id = require_tenant_id()
        restored_room_ids: list[str] = []
        for room in rooms:
            if not spec_room_ids or room.id in spec_room_ids:
                restored_room_ids.append(room.id)
                await session.execute(
                    update(Room)
                    .where(Room.tenant_id == tenant_id, Room.id == room.id)
                    .values(archived_at=None)
                )
        if restored_lifecycle == "live":
            await self._sync_room_schedules(
                session,
                spec=spec,
                room_ids=restored_room_ids,
                user=user,
                active=True,
            )
        await session.execute(
            update(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == tenant_id,
                WorkflowDraft.id == draft.id,
            )
            .values(
                lifecycle=restored_lifecycle,
                revision=WorkflowDraft.revision + 1,
                updated_at=func.now(),
            )
        )
        await session.commit()
        rooms_changed_fn = getattr(self._room_service, "rooms_changed", None)
        if callable(rooms_changed_fn) and restored_room_ids:
            rooms_changed_fn(tenant_id, restored_room_ids)

        refreshed = await self._require_owned(session, draft.id, user.id)
        self._publish_change(require_tenant_id(), user.id)
        return await self._detail_view(session, refreshed, user.id)

    async def export_workflow(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
    ) -> WorkflowExportView:
        """Export a portable, secret-free `.workflow.yaml` document for this workflow."""
        draft = await self._require_owned(session, workflow_id, user.id)
        spec = WorkflowSpec.model_validate(draft.spec_json)
        yaml_text = export_workflow_yaml(spec)
        slug = (
            "".join(ch if ch.isalnum() else "-" for ch in spec.title.lower()).strip("-")
            or "workflow"
        )
        while "--" in slug:
            slug = slug.replace("--", "-")
        return WorkflowExportView(
            workflow_id=draft.id,
            filename=f"{slug}.workflow.yaml",
            yaml_text=yaml_text,
        )

    # ── Internal Helpers ─────────────────────────────────────────────────────

    async def _require_owned(
        self, session: AsyncSession, workflow_id: str, owner_id: str
    ) -> WorkflowDraft:
        draft = await self._workflows.get(session, workflow_id)
        if draft is None or draft.owner_id != owner_id:
            raise WorkflowNotFoundError(workflow_id)
        return draft

    async def _lock_owned(
        self, session: AsyncSession, workflow_id: str, owner_id: str
    ) -> WorkflowDraft:
        """Acquire a row-level `FOR UPDATE` lock on an owner's workflow draft."""
        draft = (
            await session.execute(
                select(WorkflowDraft)
                .where(
                    WorkflowDraft.tenant_id == require_tenant_id(),
                    WorkflowDraft.id == workflow_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if draft is None or draft.owner_id != owner_id:
            raise WorkflowNotFoundError(workflow_id)
        return draft

    async def _lock_user_quota(self, session: AsyncSession, user_id: str) -> None:
        """Serialize active-sandbox quota checks per `(tenant_id, user_id)`."""
        tenant_id = require_tenant_id()
        await session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtext(f"wf_quota:{tenant_id}"),
                    func.hashtext(user_id),
                )
            )
        )

    async def _lock_workflow_provision(
        self, session: AsyncSession, workflow_id: str
    ) -> None:
        """Serialize concurrent agent provisioning per workflow."""
        tenant_id = require_tenant_id()
        await session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtext(f"wf_prov:{tenant_id}"),
                    func.hashtext(workflow_id),
                )
            )
        )

    async def _persist_reconciled_spec(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        claimed_revision: int,
        final_spec: WorkflowSpec,
        final_yaml: str,
        room_ids_by_key: Mapping[str, str],
    ) -> None:
        """Persist reconciled `room_id` bindings without clobbering concurrent revisions."""
        tenant_id = require_tenant_id()
        updated_id = (
            await session.execute(
                update(WorkflowDraft)
                .where(
                    WorkflowDraft.tenant_id == tenant_id,
                    WorkflowDraft.id == workflow_id,
                    WorkflowDraft.revision == claimed_revision,
                )
                .values(
                    spec_json=final_spec.model_dump(mode="json"),
                    compiled_yaml=final_yaml,
                    updated_at=func.now(),
                )
                .returning(WorkflowDraft.id)
            )
        ).scalar_one_or_none()
        if updated_id is not None:
            return
        # A concurrent writer advanced the revision while rooms were being
        # created: lock the latest row and merge ONLY newly bound room_ids
        # without reverting any newer edits.
        latest = (
            await session.execute(
                select(WorkflowDraft)
                .where(
                    WorkflowDraft.tenant_id == tenant_id,
                    WorkflowDraft.id == workflow_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if latest is None:
            return
        latest_spec = WorkflowSpec.model_validate(latest.spec_json)
        merged_rooms = [
            r.model_copy(update={"room_id": room_ids_by_key[r.key]})
            if r.room_id is None and r.key in room_ids_by_key
            else r
            for r in latest_spec.rooms
        ]
        merged_spec = latest_spec.model_copy(update={"rooms": merged_rooms})
        await session.execute(
            update(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == tenant_id,
                WorkflowDraft.id == workflow_id,
            )
            .values(
                spec_json=merged_spec.model_dump(mode="json"),
                compiled_yaml=compile_workflow_to_template_v2(merged_spec),
                updated_at=func.now(),
            )
        )

    def _validate_catalog_services(self, spec: WorkflowSpec) -> None:
        unknown = sorted(
            {
                conn.service
                for room in spec.rooms
                for conn in room.connectors
                if conn.service not in self._catalog
            }
        )
        if unknown:
            raise WorkflowValidationError(
                f"Unknown connector service(s): {', '.join(unknown)}.",
                code="unknown_connector",
            )

    async def _check_connected_ceilings(
        self, session: AsyncSession, user_id: str, spec: WorkflowSpec
    ) -> None:
        tiers_by_service = _active_connector_tiers(spec)
        if not tiers_by_service:
            return
        conns = {
            c.service: c
            for c in await self._connections.list_connections(session, user_id)
        }
        for service, tiers in sorted(tiers_by_service.items()):
            conn = conns.get(service)
            if conn is None or conn.status != "active":
                continue
            for tier in sorted(tiers):
                if _tier_exceeds_ceiling(tier, conn.consent):
                    raise WorkflowCeilingExceededError(service, tier, conn.consent)

    async def _require_all_connectors_active(
        self, session: AsyncSession, user_id: str, spec: WorkflowSpec
    ) -> None:
        tiers_by_service = _active_connector_tiers(spec)
        if not tiers_by_service:
            return
        conns = {
            c.service: c
            for c in await self._connections.list_connections(session, user_id)
        }
        missing: list[str] = []
        ceiling_violations: list[dict[str, str]] = []
        for service, tiers in sorted(tiers_by_service.items()):
            conn = conns.get(service)
            if conn is None or conn.status != "active":
                missing.append(service)
                continue
            for tier in sorted(tiers):
                if _tier_exceeds_ceiling(tier, conn.consent):
                    ceiling_violations.append(
                        {
                            "service": service,
                            "requested_tier": tier,
                            "ceiling": conn.consent,
                        }
                    )
        if missing or ceiling_violations:
            parts: list[str] = []
            if missing:
                parts.append(
                    f"Connect required service(s) before going live: {', '.join(missing)}."
                )
            if ceiling_violations:
                names = ", ".join(sorted({v["service"] for v in ceiling_violations}))
                parts.append(f"Reconnect with Write access for: {names}.")
            raise WorkflowPromoteBlockedError(
                " ".join(parts),
                missing_connectors=missing,
                ceiling_violations=ceiling_violations,
            )

    async def _create_group_unique(
        self,
        session: AsyncSession,
        title: str,
        draft_id: str,
        description: str | None,
    ) -> Any:
        base = _sanitize_group_name(title)
        try:
            async with session.begin_nested():
                return await self._groups.create(
                    session,
                    name=base,
                    description=description,
                    color=None,
                    parent_group_id=None,
                )
        except RoomGroupNameTaken:
            unique_name = f"{base} ({draft_id[:8]})"
            return await self._groups.create(
                session,
                name=unique_name,
                description=description,
                color=None,
                parent_group_id=None,
            )

    async def _spawn_workflow_room(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        room_spec: WorkflowRoomSpec,
        spec: WorkflowSpec,
        group_id: str | None,
        is_sandbox: bool,
        user: User,
        is_admin: bool,
        is_operator: bool,
    ) -> Room:
        role_specs = [
            RoleSpec(
                name=role.name,
                instructions=role.instructions or f"Act as {role.name}.",
                exclusive=role.exclusive,
            )
            for role in room_spec.roles
        ]
        result = await self._room_service.create_room(
            RoomCreateConfig(
                name=room_spec.name,
                description=room_spec.role or room_spec.name,
                internal_only=True,
                group_id=None,
                owner_id=user.id,
                created_by=user.id,
                acting_user_id=user.id,
                acting_is_admin=is_admin,
                acting_is_operator=is_operator,
                read_visibility="private",
                roles=role_specs or None,
                workflow_id=workflow_id,
                is_sandbox=is_sandbox,
            )
        )
        room = result.room
        meta = dict(room.metadata_ or {})
        meta.update(_room_workflow_metadata(room_spec, spec))
        update_values: dict[str, Any] = {"metadata_": meta}
        if group_id is not None:
            update_values["group_id"] = group_id
        await session.execute(
            update(Room)
            .where(Room.tenant_id == require_tenant_id(), Room.id == room.id)
            .values(**update_values)
        )
        member_client = await self._ensure_member_client(session, user)
        await session.execute(
            pg_insert(ClientRoom)
            .values(
                tenant_id=require_tenant_id(),
                client_id=member_client.id,
                room_id=room.id,
            )
            .on_conflict_do_nothing()
        )
        await session.flush()
        return room

    async def _ensure_member_client(self, session: AsyncSession, user: User) -> Client:
        """Return or create the user's tenant-scoped `member` client row."""
        tenant_id = require_tenant_id()
        existing = (
            await session.execute(
                select(Client).where(
                    Client.tenant_id == tenant_id,
                    Client.user_id == user.id,
                    Client.type == MEMBER_CLIENT_TYPE,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing
        await session.execute(
            pg_insert(Client)
            .values(
                id=str(uuid.uuid4()),
                tenant_id=tenant_id,
                transport_user_id=f"@switch-member-{user.id}:{self._id_server_name}",
                display_name=user.name,
                type=MEMBER_CLIENT_TYPE,
                user_id=user.id,
            )
            .on_conflict_do_nothing()
        )
        await session.flush()
        client = (
            await session.execute(
                select(Client).where(
                    Client.tenant_id == tenant_id,
                    Client.user_id == user.id,
                    Client.type == MEMBER_CLIENT_TYPE,
                )
            )
        ).scalar_one_or_none()
        if client is None:
            raise RuntimeError(
                f"No member client for user {user.id} after creating one."
            )
        return client

    async def _reconcile_rooms(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        spec: WorkflowSpec,
        existing_room_ids: Mapping[str, str],
        group_id: str | None,
        is_sandbox: bool,
        user: User,
        is_admin: bool,
        is_operator: bool,
    ) -> tuple[list[WorkflowRoomSpec], dict[str, str]]:
        reconciled: list[WorkflowRoomSpec] = []
        room_ids_by_key: dict[str, str] = {}
        kept_room_ids: set[str] = set()

        # Fallback map of active workflow rooms by `workflow_room_key` so retries
        # after partial `_reconcile_rooms` failure reuse already-created rooms
        # instead of spawning duplicates.
        existing_wf_rooms = await self._workflows.list_workflow_rooms(
            session, workflow_id
        )
        fallback_room_ids: dict[str, str] = {}
        for r in existing_wf_rooms:
            if r.archived_at is not None:
                continue
            rk = (r.metadata_ or {}).get(WORKFLOW_ROOM_KEY_META)
            if isinstance(rk, str) and rk not in fallback_room_ids:
                fallback_room_ids[rk] = r.id

        for room_spec in spec.rooms:
            existing_id = existing_room_ids.get(room_spec.key) or fallback_room_ids.get(
                room_spec.key
            )
            if existing_id is not None:
                room = await self._rooms.get(session, existing_id)
                if room is not None and room.workflow_id == workflow_id:
                    meta = dict(room.metadata_ or {})
                    meta.update(_room_workflow_metadata(room_spec, spec))
                    values: dict[str, Any] = {
                        "name": room_spec.name,
                        "description": room_spec.role or room_spec.name,
                        "metadata_": meta,
                    }
                    if group_id is not None and room.group_id is None:
                        values["group_id"] = group_id
                    if room_spec.require_private:
                        values["read_visibility"] = "private"
                    await session.execute(
                        update(Room)
                        .where(
                            Room.tenant_id == require_tenant_id(), Room.id == room.id
                        )
                        .values(**values)
                    )
                    room_ids_by_key[room_spec.key] = room.id
                    kept_room_ids.add(room.id)
                    reconciled.append(room_spec.model_copy(update={"room_id": room.id}))
                    continue

            created = await self._spawn_workflow_room(
                session,
                workflow_id=workflow_id,
                room_spec=room_spec,
                spec=spec,
                group_id=group_id,
                is_sandbox=is_sandbox,
                user=user,
                is_admin=is_admin,
                is_operator=is_operator,
            )
            room_ids_by_key[room_spec.key] = created.id
            kept_room_ids.add(created.id)
            reconciled.append(room_spec.model_copy(update={"room_id": created.id}))

        # Archive any workflow rooms whose keys were removed from the spec.
        now = datetime.now(UTC)
        all_wf_rooms = await self._workflows.list_workflow_rooms(session, workflow_id)
        for room in all_wf_rooms:
            if room.id not in kept_room_ids and room.archived_at is None:
                if room.is_sandbox:
                    await self._sweep_rooms_in_tx(session, [room])
                await session.execute(
                    update(Room)
                    .where(Room.tenant_id == require_tenant_id(), Room.id == room.id)
                    .values(archived_at=now)
                )

        # Keep each room's compiled instructions synced with the full workflow graph
        # (including target room IDs for `handoff_to_linked_room`).
        reconciled_spec = spec.model_copy(update={"rooms": reconciled})
        for room_spec in reconciled:
            if room_spec.room_id is None:
                continue
            await session.execute(
                update(Room)
                .where(
                    Room.tenant_id == require_tenant_id(),
                    Room.id == room_spec.room_id,
                )
                .values(
                    instructions=_compile_room_instructions(
                        room_spec,
                        reconciled_spec,
                        is_sandbox=is_sandbox,
                        room_ids_by_key=room_ids_by_key,
                    )
                )
            )

        return reconciled, room_ids_by_key

    async def _reconcile_links(
        self,
        session: AsyncSession,
        room_ids_by_key: Mapping[str, str],
        spec: WorkflowSpec,
    ) -> None:
        """Keep `room_links` between this workflow's rooms in sync with `spec.handoffs`."""
        wf_room_ids = set(room_ids_by_key.values())
        desired: dict[tuple[str, str], str] = {}
        for handoff in spec.handoffs:
            src_id = room_ids_by_key.get(handoff.from_room)
            dst_id = room_ids_by_key.get(handoff.to_room)
            if src_id and dst_id and src_id != dst_id:
                desired[(src_id, dst_id)] = handoff.label

        existing_all = await self._links.list_all(session)
        existing_in_wf = {
            (src, dst): label
            for src, dst, label in existing_all
            if src in wf_room_ids and dst in wf_room_ids
        }

        for src, dst in list(existing_in_wf):
            if (src, dst) not in desired or existing_in_wf[(src, dst)] != desired[
                (src, dst)
            ]:
                await self._links.detach(session, src, dst)
        for (src, dst), label in desired.items():
            if (src, dst) not in existing_in_wf or existing_in_wf[(src, dst)] != label:
                await self._links.attach(session, src, dst, label)

    async def _sweep_rooms_in_tx(
        self,
        session: AsyncSession,
        rooms: list[Room],
        *,
        workflow_id: str | None = None,
        max_seq_by_room: Mapping[str, int] | None = None,
    ) -> tuple[list[str], int]:
        swept: list[str] = []
        total_deleted = 0
        tenant_id = require_tenant_id()
        for room in rooms:
            # Lock the Room row and verify `is_sandbox IS TRUE` inside the
            # transaction so a racing `promote()` can never lose live messages.
            locked = (
                await session.execute(
                    select(Room)
                    .where(Room.tenant_id == tenant_id, Room.id == room.id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if locked is None:
                continue
            if not locked.is_sandbox:
                raise WorkflowLiveRoomSweepError(
                    workflow_id or locked.workflow_id or locked.id
                )
            room_max_seq = (
                max_seq_by_room.get(locked.id) if max_seq_by_room is not None else None
            )
            if room_max_seq == 0:
                swept.append(locked.id)
                continue
            while True:
                batch = await self._messages.delete_room_messages(
                    session, locked.id, limit=SWEEP_BATCH_SIZE, max_seq=room_max_seq
                )
                if not batch.event_ids:
                    break
                await self._retention.delete_bridge_mappings(session, batch.event_ids)
                await self._retention.delete_agent_copies(session, batch.message_keys)
                await self._retention.delete_pending_decisions(
                    session, batch.message_keys
                )
                total_deleted += len(batch.event_ids)
                if len(batch.event_ids) < SWEEP_BATCH_SIZE:
                    break
            swept.append(locked.id)
        return swept, total_deleted

    async def _sync_room_schedules(
        self,
        session: AsyncSession,
        *,
        spec: WorkflowSpec,
        room_ids: list[str],
        user: User,
        active: bool,
    ) -> None:
        """Reconcile workflow-declared ``schedule`` triggers into ``room_schedules``.

        Only touches schedules tracked in ``Room.metadata_["workflow_schedule_ids"]``
        so manual user-created schedules in the same room are never disturbed.
        """
        from switch_core.db.models import RoomSchedule
        from switch_core.room_schedules import ScheduleError, next_cron_run

        if not room_ids:
            return
        tenant_id = require_tenant_id()
        spec_by_room_id = {r.room_id: r for r in spec.rooms if r.room_id is not None}
        now = datetime.now(UTC)

        for room_id in room_ids:
            room = await session.get(Room, room_id)
            if room is None:
                continue
            meta = dict(room.metadata_) if isinstance(room.metadata_, dict) else {}
            old_ids = [
                sid
                for sid in (meta.get("workflow_schedule_ids") or [])
                if isinstance(sid, str) and sid
            ]
            if old_ids:
                await session.execute(
                    delete(RoomSchedule).where(
                        RoomSchedule.tenant_id == tenant_id,
                        RoomSchedule.room_id == room.id,
                        RoomSchedule.id.in_(old_ids),
                    )
                )

            new_ids: list[str] = []
            room_spec = spec_by_room_id.get(room.id)
            if (
                active
                and room_spec is not None
                and not room.is_sandbox
                and room.archived_at is None
            ):
                schedule_triggers = [
                    t for t in room_spec.triggers if t.kind == "schedule" and t.cron
                ]
                if schedule_triggers:
                    agent_ids = [
                        row[0]
                        for row in (
                            await session.execute(
                                select(room_agents.c.agent_id).where(
                                    room_agents.c.tenant_id == tenant_id,
                                    room_agents.c.room_id == room.id,
                                )
                            )
                        ).all()
                    ]
                    if agent_ids:
                        for trigger in schedule_triggers:
                            assert trigger.cron is not None
                            tz = trigger.timezone or "UTC"
                            try:
                                next_run = next_cron_run(trigger.cron, tz, now)
                            except ScheduleError as exc:
                                logger.warning(
                                    "Skipping invalid schedule trigger %r on room %s: %s",
                                    trigger.cron,
                                    room.id,
                                    exc,
                                )
                                continue
                            label = (trigger.label or "Scheduled workflow run").strip()
                            prompt_text = (
                                f"[{label}] Run this scheduled workflow check for "
                                f"{room.name} per your instructions."
                            )
                            sched = RoomSchedule(
                                room_id=room.id,
                                author_id=user.id,
                                agent_ids=agent_ids,
                                text=prompt_text,
                                cron=trigger.cron,
                                timezone=tz,
                                paused=False,
                                next_run_at=next_run,
                            )
                            session.add(sched)
                            await session.flush()
                            new_ids.append(sched.id)

            if old_ids or new_ids:
                if new_ids:
                    meta["workflow_schedule_ids"] = new_ids
                else:
                    meta.pop("workflow_schedule_ids", None)
                await session.execute(
                    update(Room)
                    .where(Room.tenant_id == tenant_id, Room.id == room.id)
                    .values(metadata_=meta)
                )

    def _summary_view(
        self,
        draft: WorkflowDraft,
        *,
        rooms_by_id: Mapping[str, tuple[Room, str | None]] | None = None,
    ) -> WorkflowSummaryView:
        spec = WorkflowSpec.model_validate(draft.spec_json)
        room_summaries: list[WorkflowSummaryRoomView] = []
        agent_names: list[str] = []
        for rspec in spec.rooms:
            for agent in rspec.agents:
                if agent.name not in agent_names:
                    agent_names.append(agent.name)
            row_pair = (
                rooms_by_id.get(rspec.room_id)
                if rooms_by_id is not None and rspec.room_id
                else None
            )
            if row_pair is not None:
                row, bridge_type = row_pair
                platform = (bridge_type or "switch").lower() if row.bridge_id else "switch"
                room_summaries.append(
                    WorkflowSummaryRoomView(
                        key=rspec.key,
                        room_id=row.id,
                        name=row.name,
                        platform=platform,
                        bridge_id=row.bridge_id,
                        external_channel_id=row.external_channel_id,
                        channel_type=row.channel_type,
                    )
                )
            else:
                room_summaries.append(
                    WorkflowSummaryRoomView(
                        key=rspec.key,
                        room_id=rspec.room_id,
                        name=rspec.name,
                        platform="switch",
                    )
                )
        return WorkflowSummaryView(
            id=draft.id,
            owner_id=draft.owner_id,
            title=draft.title,
            lifecycle=cast(WorkflowLifecycle, draft.lifecycle),
            revision=draft.revision,
            parent_workflow_id=draft.parent_workflow_id,
            source_template_id=draft.source_template_id,
            group_id=draft.group_id,
            counts=_spec_counts(spec),
            room_summaries=room_summaries,
            agent_names=agent_names,
            created_at=draft.created_at,
            updated_at=draft.updated_at,
        )

    async def _detail_view(
        self, session: AsyncSession, draft: WorkflowDraft, user_id: str
    ) -> WorkflowDetailView:
        spec = WorkflowSpec.model_validate(draft.spec_json)
        rooms = await self._workflows.list_workflow_rooms(session, draft.id)
        rooms_by_id = {r.id: r for r in rooms}
        counts_by_room = await self._workflows.room_message_counts(
            session, list(rooms_by_id)
        )
        agents_by_room: dict[str, list[str]] = {}
        agent_ids_by_room: dict[str, list[str]] = {}
        grants_by_room: dict[str, list[str]] = {}
        if rooms_by_id:
            agent_rows = await session.execute(
                select(
                    room_agents.c.room_id,
                    room_agents.c.agent_id,
                    Agent.name,
                    room_agents.c.alias,
                )
                .join(Agent, Agent.id == room_agents.c.agent_id)
                .where(
                    room_agents.c.tenant_id == require_tenant_id(),
                    room_agents.c.room_id.in_(list(rooms_by_id)),
                )
                .order_by(Agent.name)
            )
            all_agent_ids: set[str] = set()
            for r_id, a_id, a_name, a_alias in agent_rows.all():
                agents_by_room.setdefault(r_id, []).append(a_alias or a_name)
                agent_ids_by_room.setdefault(r_id, []).append(a_id)
                all_agent_ids.add(a_id)

            if all_agent_ids:
                grant_rows = await session.execute(
                    select(
                        ServiceGrant.agent_id, ServiceGrant.service, ServiceGrant.access
                    ).where(
                        ServiceGrant.tenant_id == require_tenant_id(),
                        ServiceGrant.agent_id.in_(list(all_agent_ids)),
                    )
                )
                grants_by_agent: dict[str, list[str]] = {}
                for a_id, svc, acc in grant_rows.all():
                    grants_by_agent.setdefault(a_id, []).append(f"{svc}:{acc}")
                for r_id, a_ids in agent_ids_by_room.items():
                    seen_g: list[str] = []
                    for a_id in a_ids:
                        for label in grants_by_agent.get(a_id, []):
                            if label not in seen_g:
                                seen_g.append(label)
                    grants_by_room[r_id] = seen_g

        room_views: list[WorkflowRoomView] = []
        for rspec in spec.rooms:
            if rspec.room_id and rspec.room_id in rooms_by_id:
                row = rooms_by_id[rspec.room_id]
                joined_names = agents_by_room.get(row.id, [])
                room_views.append(
                    WorkflowRoomView(
                        key=rspec.key,
                        room_id=row.id,
                        name=row.name,
                        require_private=rspec.require_private,
                        is_sandbox=row.is_sandbox,
                        bridge_id=row.bridge_id,
                        external_channel_id=row.external_channel_id,
                        channel_type=row.channel_type,
                        message_count=counts_by_room.get(row.id, 0),
                        agent_count=len(joined_names),
                        agent_ids=agent_ids_by_room.get(row.id, []),
                        agent_names=joined_names,
                        granted_connectors=grants_by_room.get(row.id, []),
                    )
                )

        # Build connector status list across all referenced services.
        referenced: dict[str, set[ConnectorTier]] = {}
        for rspec in spec.rooms:
            for conn_spec in rspec.connectors:
                referenced.setdefault(conn_spec.service, set()).add(conn_spec.tier)

        conns_by_service: dict[str, ServiceConnection] = {
            c.service: c
            for c in await self._connections.list_connections(session, user_id)
        }
        in_sandbox = draft.lifecycle != "live"
        connector_views: list[ConnectorStatusView] = []
        for service in sorted(referenced):
            conn = conns_by_service.get(service)
            connected = conn is not None and conn.status == "active"
            ceiling: Literal["read", "write"] | None = (
                cast(Literal["read", "write"], conn.consent)
                if conn is not None and conn.consent in ("read", "write")
                else None
            )
            tiers = referenced[service]
            has_write_tier = any(t in ("write", "destructive") for t in tiers)
            dry_run = in_sandbox and (not connected or has_write_tier)
            connector_views.append(
                ConnectorStatusView(
                    service=service,
                    connected=connected,
                    status=None if conn is None else conn.status,
                    ceiling=ceiling,
                    external_identity=None if conn is None else conn.external_identity,
                    dry_run=dry_run,
                )
            )

        return WorkflowDetailView(
            id=draft.id,
            owner_id=draft.owner_id,
            title=draft.title,
            lifecycle=cast(WorkflowLifecycle, draft.lifecycle),
            revision=draft.revision,
            parent_workflow_id=draft.parent_workflow_id,
            source_template_id=draft.source_template_id,
            group_id=draft.group_id,
            counts=_spec_counts(spec),
            created_at=draft.created_at,
            updated_at=draft.updated_at,
            spec=spec,
            compiled_yaml=draft.compiled_yaml,
            rooms=room_views,
            connectors=connector_views,
        )

    async def provision_sandbox_agents(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
        management: Any,
        protocol: Any,
        controller_id: str | None = None,
        broker: Any = None,
    ) -> SandboxAgentsProvisionResult:
        """Provision this workflow's dedicated agents on an online Switch device and join them to their rooms."""
        from switch_core.management.errors import ManagementError
        from switch_core.management.schemas import (
            CreateManagedAgentRequest,
            DefinitionV1,
        )

        draft = await self._require_owned(session, workflow_id, user.id)
        if draft.lifecycle == "archived":
            raise WorkflowStateError(
                "Cannot provision agents for an archived workflow."
            )

        spec = WorkflowSpec.model_validate(draft.spec_json)
        tenant_id = require_tenant_id()
        is_sandbox = draft.lifecycle != "live"

        controllers: list[dict[str, Any]] = await management.list_controllers(
            session, tenant_id, user.id
        )
        online = [c for c in controllers if c.get("state") == "online"]
        target: dict[str, Any] | None = None
        if controller_id is not None:
            target = next((c for c in online if c.get("id") == controller_id), None)
            if target is None:
                raise WorkflowError(
                    "Selected Switch device is offline or not owned by you.",
                    status_code=409,
                    code="device_offline",
                )
        elif online:
            target = online[0]

        if target is None:
            raise WorkflowError(
                "No online Switch device found. Open Switch Console or connect a device first.",
                status_code=409,
                code="no_online_device",
            )

        target_id = str(target["id"])
        target_name = str(target.get("name") or target_id)
        ready_providers = _ready_providers_on_controller(target)
        if not ready_providers:
            raise WorkflowError(
                f"Device {target_name!r} has no installed AI providers ready. Sign in to Claude, Codex, or Gemini in Switch Console first.",
                status_code=409,
                code="no_ready_provider",
            )

        await self._lock_workflow_provision(session, workflow_id)

        # Index any already-created workflow-owned agents by `(room_key, declared_lower)`
        # so retries after a partial `add_agents_to_room` failure re-join the existing
        # agent instead of spawning duplicates.
        owned_wf_agents = (
            (
                await session.execute(
                    select(Agent).where(
                        Agent.tenant_id == tenant_id,
                        Agent.owner_id == user.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        wf_agents_by_key: dict[tuple[str, str], tuple[str, str]] = {}
        for owned_agent in owned_wf_agents:
            om = (
                owned_agent.metadata_.get(WORKFLOW_OWNER_META)
                if isinstance(owned_agent.metadata_, dict)
                else None
            )
            if isinstance(om, dict) and om.get("workflow_id") == workflow_id:
                rk = str(om.get("room_key") or "")
                tok = (owned_agent.display_name or owned_agent.name).lower()
                wf_agents_by_key[(rk, tok)] = (owned_agent.id, owned_agent.name)

        room_ids_by_key = {
            r.key: r.room_id for r in spec.rooms if r.room_id is not None
        }
        provisioned: list[WorkflowProvisionedAgentView] = []
        notes: list[str] = []

        for room_spec in spec.rooms:
            if room_spec.room_id is None:
                continue
            existing_rows = (
                await session.execute(
                    select(room_agents.c.agent_id, Agent.name, room_agents.c.alias)
                    .join(Agent, Agent.id == room_agents.c.agent_id)
                    .where(
                        room_agents.c.tenant_id == tenant_id,
                        room_agents.c.room_id == room_spec.room_id,
                    )
                )
            ).all()
            existing_by_token: dict[str, tuple[str, str]] = {}
            for a_id, a_name, a_alias in existing_rows:
                existing_by_token[a_name.lower()] = (a_id, a_name)
                if a_alias:
                    existing_by_token[a_alias.lower()] = (a_id, a_name)

            for agent_spec in room_spec.agents:
                declared = agent_spec.name
                agent_instructions = _compile_agent_instructions(
                    agent_spec,
                    room_spec,
                    spec,
                    is_sandbox=is_sandbox,
                    room_ids_by_key=room_ids_by_key,
                )
                if declared.lower() in existing_by_token:
                    a_id, a_name = existing_by_token[declared.lower()]
                    # Best-effort refresh of managed agent instructions when re-syncing.
                    try:
                        existing_def, _ = await management._owned_definition(
                            session, tenant_id, user.id, a_id
                        )
                        raw_def = dict(existing_def.definition or {})
                        raw_def["instructions"] = agent_instructions
                        await management.patch_managed_agent(
                            session,
                            tenant_id,
                            user.id,
                            a_id,
                            definition=DefinitionV1.model_validate(raw_def),
                            desired_state=None,
                            controller_id=None,
                            controller_id_given=False,
                            protocol=protocol,
                            expected_revision=None,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Failed refreshing managed agent %s instructions for workflow %s: %s",
                            a_id,
                            workflow_id,
                            exc,
                        )
                        notes.append(
                            f"Could not refresh instructions for @{declared}: {exc}"
                        )
                    provisioned.append(
                        WorkflowProvisionedAgentView(
                            room_key=room_spec.key,
                            room_id=room_spec.room_id,
                            declared_name=declared,
                            agent_id=a_id,
                            agent_name=a_name,
                            provider=agent_spec.provider,
                            controller_name=target_name,
                            status="already_in_room",
                        )
                    )
                    continue

                # Reuse an existing workflow-owned agent if it was created earlier
                # (e.g. partial failure before `add_agents_to_room`).
                reused = wf_agents_by_key.get((room_spec.key, declared.lower()))
                if reused is not None:
                    reused_id, reused_name = reused
                    await self._room_service.add_agents_to_room(
                        room_id=room_spec.room_id,
                        agent_ids=[reused_id],
                    )
                    if reused_name.lower() != declared.lower():
                        await self._rooms.set_alias(
                            session, room_spec.room_id, reused_id, declared
                        )
                        await session.commit()
                    provisioned.append(
                        WorkflowProvisionedAgentView(
                            room_key=room_spec.key,
                            room_id=room_spec.room_id,
                            declared_name=declared,
                            agent_id=reused_id,
                            agent_name=reused_name,
                            provider=agent_spec.provider,
                            controller_name=target_name,
                            status="already_in_room",
                        )
                    )
                    continue

                chosen_provider = (
                    agent_spec.provider
                    if agent_spec.provider in ready_providers
                    else ready_providers[0]
                )
                if chosen_provider != agent_spec.provider:
                    notes.append(
                        f"@{declared} requested {agent_spec.provider}; provisioned on {chosen_provider} (ready on {target_name})."
                    )
                short_wf = workflow_id[:6]
                candidates = [
                    declared,
                    f"{declared}-{short_wf}",
                    f"{declared}-{short_wf}-2",
                    f"{declared}-{uuid.uuid4().hex[:6]}",
                ]
                created_view: dict[str, Any] | None = None
                chosen_name = declared
                last_err: Exception | None = None
                for cand in candidates:
                    try:
                        created_view = await management.create_managed_agent(
                            session,
                            tenant_id,
                            user.id,
                            CreateManagedAgentRequest(
                                name=cand,
                                description=room_spec.role
                                or f"Workflow agent for {room_spec.name}",
                                display_name=declared,
                                controller_id=target_id,
                                desired_state="running",
                                definition=DefinitionV1(
                                    provider=cast(Any, chosen_provider),
                                    instructions=agent_instructions,
                                    auto_approve=agent_spec.auto_approve,
                                ),
                            ),
                            protocol,
                            from_template=True,
                        )
                        chosen_name = cand
                        break
                    except ManagementError as exc:
                        last_err = exc
                        if exc.status_code == 409:
                            continue
                        raise WorkflowError(
                            exc.message,
                            status_code=exc.status_code,
                            code=exc.code,
                        ) from exc

                if created_view is None:
                    raise WorkflowError(
                        f"Could not provision agent @{declared}: {last_err}",
                        status_code=409,
                        code="agent_provision_failed",
                    )

                agent_id = str(created_view["agent_id"])
                # Stamp workflow ownership on the Agent row so draft/fork agents
                # stay hidden from roster clutter and are cleaned up on archive.
                agent_row = await session.get(Agent, agent_id)
                if agent_row is not None:
                    existing_meta = (
                        dict(agent_row.metadata_)
                        if isinstance(agent_row.metadata_, dict)
                        else {}
                    )
                    existing_meta[WORKFLOW_OWNER_META] = {
                        "workflow_id": workflow_id,
                        "room_key": room_spec.key,
                        "is_sandbox": is_sandbox,
                        "workflow_title": spec.title,
                    }
                    await session.execute(
                        update(Agent)
                        .where(Agent.tenant_id == tenant_id, Agent.id == agent_id)
                        .values(metadata_=existing_meta)
                    )
                    await session.commit()

                try:
                    await self._room_service.add_agents_to_room(
                        room_id=room_spec.room_id,
                        agent_ids=[agent_id],
                    )
                except Exception:
                    # Compensate by deleting the newly created agent so partial
                    # failure never strands an orphan agent outside the room.
                    try:
                        await management.delete_managed_agent(
                            session, tenant_id, agent_id, owner_id=user.id
                        )
                    except Exception as cleanup_exc:
                        logger.warning(
                            "Failed cleaning up managed agent %s after room join failure: %s",
                            agent_id,
                            cleanup_exc,
                        )
                    if hasattr(protocol, "delete_agent"):
                        try:
                            await protocol.delete_agent(agent_id=agent_id)
                        except Exception as cleanup_exc:
                            logger.warning(
                                "Failed deleting agent %s via protocol after room join failure: %s",
                                agent_id,
                                cleanup_exc,
                            )
                    raise
                if chosen_name.lower() != declared.lower():
                    await self._rooms.set_alias(
                        session, room_spec.room_id, agent_id, declared
                    )
                    await session.commit()

                provisioned.append(
                    WorkflowProvisionedAgentView(
                        room_key=room_spec.key,
                        room_id=room_spec.room_id,
                        declared_name=declared,
                        agent_id=agent_id,
                        agent_name=chosen_name,
                        provider=chosen_provider,
                        controller_name=target_name,
                        status="created",
                    )
                )

        if broker is not None:
            for room_spec in spec.rooms:
                grant_notes = await self._sync_room_agent_grants(
                    session, room_spec=room_spec, user=user, broker=broker
                )
                notes.extend(grant_notes)
            await session.commit()

        self._publish_change(tenant_id, user.id)
        return SandboxAgentsProvisionResult(
            workflow_id=workflow_id,
            controller_id=target_id,
            controller_name=target_name,
            agents=provisioned,
            notes=notes,
        )

    async def get_sandbox_room_messages(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
        limit: int = 25,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return recent messages per workflow room so Switch Buddy can inspect sandbox runs."""
        draft = await self._require_owned(session, workflow_id, user.id)
        spec = WorkflowSpec.model_validate(draft.spec_json)
        tenant_id = require_tenant_id()
        out: dict[str, list[dict[str, Any]]] = {}
        for rspec in spec.rooms:
            if not rspec.room_id:
                continue
            rows = (
                (
                    await session.execute(
                        select(Message)
                        .where(
                            Message.tenant_id == tenant_id,
                            Message.room_id == rspec.room_id,
                            Message.event_type == MESSAGE_EVENT_TYPE,
                        )
                        .order_by(Message.seq.desc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            rx_rows = (
                (
                    await session.execute(
                        select(Message).where(
                            Message.tenant_id == tenant_id,
                            Message.room_id == rspec.room_id,
                            Message.event_type == "m.reaction",
                        )
                    )
                )
                .scalars()
                .all()
            )
            reactions_by_target: dict[str, dict[str, list[str]]] = {}
            for rx in rx_rows:
                rel = (
                    rx.content.get("m.relates_to")
                    if isinstance(rx.content, dict)
                    else None
                )
                if (
                    isinstance(rel, dict)
                    and rel.get("rel_type") == "m.annotation"
                    and isinstance(rel.get("event_id"), str)
                    and isinstance(rel.get("key"), str)
                ):
                    target_id = rel["event_id"]
                    emoji_key = rel["key"]
                    sender_label = rx.sender_name or rx.sender_id
                    bucket = reactions_by_target.setdefault(target_id, {}).setdefault(
                        emoji_key, []
                    )
                    if sender_label not in bucket:
                        bucket.append(sender_label)

            messages_list: list[dict[str, Any]] = []
            for m in reversed(rows):
                content = m.content if isinstance(m.content, dict) else {}
                thread_root = m.thread_root_event_id or thread_root_of(content)
                msg_reactions = [
                    {"emoji": emoji_key, "count": len(senders), "senders": senders}
                    for emoji_key, senders in reactions_by_target.get(
                        m.transport_event_id, {}
                    ).items()
                ]
                messages_list.append(
                    {
                        "id": m.id,
                        "event_id": m.transport_event_id,
                        "seq": m.seq,
                        "sender": m.sender_name or m.sender_id,
                        "body": str(content.get("body") or m.body or ""),
                        "thread_root_id": thread_root,
                        "reactions": msg_reactions,
                        "sent_at": (
                            m.sent_at.isoformat()
                            if hasattr(m.sent_at, "isoformat")
                            else m.sent_at
                        ),
                    }
                )
            out[rspec.key] = messages_list
        return out

    async def get_sandbox_audit_trace(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
        limit: int = 40,
    ) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
        """Return per-room tool call activity trace and live connector grants for Buddy auditing."""
        draft = await self._require_owned(session, workflow_id, user.id)
        spec = WorkflowSpec.model_validate(draft.spec_json)
        tenant_id = require_tenant_id()
        tool_traces: dict[str, list[dict[str, Any]]] = {}
        effective_grants: dict[str, list[dict[str, Any]]] = {}

        for rspec in spec.rooms:
            if not rspec.room_id:
                continue

            agent_rows = (
                await session.execute(
                    select(Agent.id, Agent.name, room_agents.c.alias)
                    .join(room_agents, room_agents.c.agent_id == Agent.id)
                    .where(
                        room_agents.c.tenant_id == tenant_id,
                        room_agents.c.room_id == rspec.room_id,
                    )
                )
            ).all()
            agent_label_by_id = {
                a_id: (a_alias or a_name) for a_id, a_name, a_alias in agent_rows
            }

            activity_rows = (
                (
                    await session.execute(
                        select(AgentSessionActivityItem)
                        .where(
                            AgentSessionActivityItem.tenant_id == tenant_id,
                            AgentSessionActivityItem.room_id == rspec.room_id,
                            AgentSessionActivityItem.kind == "tool-activity",
                        )
                        .order_by(AgentSessionActivityItem.occurred_at.desc())
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            tool_traces[rspec.key] = [
                {
                    "agent": agent_label_by_id.get(item.agent_id, item.agent_id),
                    "tool": item.title,
                    "status": item.status,
                    "thread_id": item.thread_id,
                    "detail": (item.text[:240] if item.text else ""),
                    "occurred_at": item.occurred_at.isoformat(),
                }
                for item in reversed(activity_rows)
            ]

            room_grants: list[dict[str, Any]] = []
            if agent_label_by_id:
                grant_rows = (
                    (
                        await session.execute(
                            select(ServiceGrant)
                            .where(
                                ServiceGrant.tenant_id == tenant_id,
                                ServiceGrant.agent_id.in_(list(agent_label_by_id)),
                            )
                            .order_by(ServiceGrant.service)
                        )
                    )
                    .scalars()
                    .all()
                )
                for g in grant_rows:
                    room_grants.append(
                        {
                            "agent": agent_label_by_id.get(g.agent_id, g.agent_id),
                            "service": g.service,
                            "access": g.access,
                            "destructive_mode": g.destructive_mode,
                            "tool_mode": g.tool_mode,
                            "tools": list(g.tools or []),
                            "resources": dict(g.resources or {}),
                        }
                    )
            effective_grants[rspec.key] = room_grants

        return tool_traces, effective_grants

    async def _sync_room_agent_grants(
        self,
        session: AsyncSession,
        *,
        room_spec: WorkflowRoomSpec,
        user: User,
        broker: Any,
    ) -> list[str]:
        """Sync room connector tiers & scopes to real `ServiceGrant`s on the user's agents in the room."""
        from switch_core.connections.broker import ServiceError

        if not room_spec.room_id:
            return []
        tenant_id = require_tenant_id()
        agents_in_room = (
            (
                await session.execute(
                    select(Agent)
                    .join(room_agents, room_agents.c.agent_id == Agent.id)
                    .where(
                        room_agents.c.tenant_id == tenant_id,
                        room_agents.c.room_id == room_spec.room_id,
                        Agent.owner_id == user.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        if not agents_in_room:
            return []

        notes: list[str] = []
        active_services = {
            c.service for c in room_spec.connectors if c.tier != "off"
        }

        async def _revoke_agent_grant(agent_id: str, service_slug: str) -> None:
            existing = await self._connections.get_grant(
                session, agent_id, service_slug
            )
            if existing is None:
                return
            if hasattr(broker, "revoke_grant"):
                try:
                    await broker.revoke_grant(session, existing, user.id)
                    return
                except Exception as exc:
                    logger.warning(
                        "Failed revoking %s grant on agent %s via broker: %s",
                        service_slug,
                        agent_id,
                        exc,
                    )
                    notes.append(
                        f"Could not revoke {service_slug} grant cleanly: {exc}"
                    )
                    return
            await self._connections.delete_grant(session, existing.id)

        # Revoke any orphaned grants on workflow-owned agents for connectors
        # that were removed from `room_spec.connectors`.
        for agent in agents_in_room:
            is_wf_owned = (
                isinstance(agent.metadata_, dict)
                and WORKFLOW_OWNER_META in agent.metadata_
            )
            if not is_wf_owned:
                continue
            existing_grants = await self._connections.list_grants(session, agent.id)
            for existing_grant in existing_grants:
                if existing_grant.service not in active_services:
                    await _revoke_agent_grant(agent.id, existing_grant.service)

        for conn_spec in room_spec.connectors:
            if conn_spec.tier == "off":
                for agent in agents_in_room:
                    await _revoke_agent_grant(agent.id, conn_spec.service)
                continue

            user_conn = await self._connections.get_connection(
                session, user.id, conn_spec.service
            )
            if user_conn is None or user_conn.status != "active":
                continue

            access = "write" if conn_spec.tier in ("write", "destructive") else "read"
            destructive_mode = "allow" if conn_spec.tier == "destructive" else "off"
            resources: dict[str, Any] = {}
            scope_clean = (conn_spec.scope or "").strip()
            if scope_clean and not scope_clean.startswith("<"):
                resource_key: str | None = None
                try:
                    grant_res = await broker.list_grant_resources(
                        session, owner_id=user.id, service=conn_spec.service
                    )
                    if grant_res is not None and getattr(
                        grant_res, "resource_key", None
                    ):
                        resource_key = str(grant_res.resource_key)
                except Exception as exc:
                    logger.warning(
                        "Failed resolving grant resource_key for %s: %s",
                        conn_spec.service,
                        exc,
                    )
                    resource_key = None
                if (
                    resource_key is None
                    and conn_spec.service == "github"
                    and "/" in scope_clean
                ):
                    resource_key = "repositories"
                scope_items = [
                    item.strip()
                    for item in scope_clean.split(",")
                    if item.strip()
                ]
                if not resource_key or not scope_items:
                    # Fail CLOSED: never silently grant unrestricted account-wide
                    # access when an explicit resource scope was requested.
                    notes.append(
                        f"Skipped granting {conn_spec.service}: could not resolve explicit resource scope '{scope_clean}'."
                    )
                    continue
                resources = {resource_key: scope_items}

            for agent in agents_in_room:
                try:
                    await broker.set_grant(
                        session,
                        agent=agent,
                        actor_id=user.id,
                        service=conn_spec.service,
                        access=access,
                        tool_mode=None,
                        tools=None,
                        resources=resources,
                        destructive_mode=destructive_mode,
                    )
                except ServiceError as exc:
                    notes.append(
                        f"Could not grant {conn_spec.service} to @{agent.name}: {exc.message}"
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed syncing %s grant to agent %s: %s",
                        conn_spec.service,
                        agent.id,
                        exc,
                    )
        return notes

    async def _preflight_channel_bindings(
        self,
        *,
        spec: WorkflowSpec,
        bindings: Mapping[str, RoomChannelBinding],
        acting_user_id: str,
        acting_is_operator: bool,
    ) -> None:
        """Validate all requested Slack/Discord channel bindings BEFORE sweeping or committing Live."""
        if not bindings:
            return
        collab_lifecycle = getattr(self._room_service, "_collab_lifecycle", None)
        if collab_lifecycle is None:
            return

        rooms_by_key = {r.key: r for r in spec.rooms}
        private_violations: list[str] = []
        for room_key, binding in bindings.items():
            room_spec = rooms_by_key.get(room_key)
            if room_spec is None or room_spec.room_id is None:
                continue
            try:
                await self._room_service._require_tenant_bridge(binding.bridge_id)
            except Exception as exc:
                raise WorkflowValidationError(
                    f"Messaging app for {room_spec.name} is unavailable: {exc}",
                    code="bridge_unavailable",
                ) from exc

            collaboration_core = collab_lifecycle.get(binding.bridge_id)
            if collaboration_core is None:
                raise WorkflowValidationError(
                    f"Messaging app for {room_spec.name} is not currently connected.",
                    code="bridge_not_running",
                )

            if binding.external_channel_id is None:
                try:
                    await self._room_service._require_channel_creation(
                        binding.bridge_id
                    )
                    if binding.channel_type == "channel_private":
                        private_creator_fn = getattr(
                            self._room_service, "_private_channel_creator", None
                        )
                        if callable(private_creator_fn):
                            await private_creator_fn(
                                collaboration_core,
                                binding.bridge_id,
                                "channel_private",
                                acting_user_id,
                            )
                except Exception as exc:
                    raise WorkflowValidationError(
                        str(exc),
                        code="channel_creation_disabled",
                    ) from exc
            else:
                try:
                    await self._room_service._check_existing_channel(
                        collaboration_core,
                        binding.bridge_id,
                        binding.external_channel_id,
                        acting_user_id=acting_user_id,
                        acting_is_operator=acting_is_operator,
                        except_room_id=room_spec.room_id,
                    )
                    actual_type = await collaboration_core.adapter.get_channel_type(
                        binding.external_channel_id
                    )
                except Exception as exc:
                    raise WorkflowValidationError(
                        f"Cannot bind channel {binding.external_channel_id} for {room_spec.name}: {exc}",
                        code="channel_binding_invalid",
                    ) from exc
                if room_spec.require_private and actual_type != "channel_private":
                    private_violations.append(room_key)

        if private_violations:
            raise WorkflowPromoteBlockedError(
                "Private-only workflow rooms cannot be bound to public channels.",
                private_channel_violations=private_violations,
            )

    async def _cleanup_workflow_agents(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        user: User,
        broker: Any = None,
        management: Any = None,
        protocol: Any = None,
        keep_declared_by_room: Mapping[str, set[str]] | None = None,
        sandbox_only: bool = True,
    ) -> list[str]:
        """Stop and delete agents exclusively owned by `workflow_id`.

        Never touches pre-existing user agents (those have no `workflow_owner`
        metadata matching `workflow_id`).
        """
        tenant_id = require_tenant_id()
        owned_agents = (
            (
                await session.execute(
                    select(Agent).where(
                        Agent.tenant_id == tenant_id,
                        Agent.owner_id == user.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        targets: list[Agent] = []
        for agent in owned_agents:
            md = agent.metadata_ if isinstance(agent.metadata_, dict) else {}
            owner_meta = md.get(WORKFLOW_OWNER_META)
            if not isinstance(owner_meta, dict):
                continue
            if owner_meta.get("workflow_id") != workflow_id:
                continue
            if sandbox_only and owner_meta.get("is_sandbox") is not True:
                continue
            if keep_declared_by_room is not None:
                room_key = owner_meta.get("room_key")
                allowed_names = (
                    keep_declared_by_room.get(str(room_key))
                    if isinstance(room_key, str)
                    else None
                )
                declared_token = (agent.display_name or agent.name).lower()
                if allowed_names is not None and declared_token in allowed_names:
                    continue
            targets.append(agent)

        deleted_ids: list[str] = []
        for agent in targets:
            # Revoke active connector grants and provider tokens before removing agent.
            if broker is not None and hasattr(broker, "revoke_grant"):
                for existing_grant in await self._connections.list_grants(
                    session, agent.id
                ):
                    try:
                        await broker.revoke_grant(session, existing_grant, user.id)
                    except Exception as exc:
                        logger.warning(
                            "Failed revoking %s grant while cleaning up agent %s: %s",
                            existing_grant.service,
                            agent.id,
                            exc,
                        )
            if management is not None:
                try:
                    await management.delete_managed_agent(
                        session, tenant_id, agent.id, owner_id=user.id
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed deleting managed agent definition %s during workflow cleanup: %s",
                        agent.id,
                        exc,
                    )
            if protocol is not None and hasattr(protocol, "delete_agent"):
                try:
                    await protocol.delete_agent(agent_id=agent.id)
                    deleted_ids.append(agent.id)
                    continue
                except Exception as exc:
                    logger.warning(
                        "Failed deleting workflow agent %s via protocol: %s",
                        agent.id,
                        exc,
                    )
            await session.execute(
                delete(room_agents).where(
                    room_agents.c.tenant_id == tenant_id,
                    room_agents.c.agent_id == agent.id,
                )
            )
            await session.execute(
                delete(ServiceGrant).where(
                    ServiceGrant.tenant_id == tenant_id,
                    ServiceGrant.agent_id == agent.id,
                )
            )
            await session.execute(
                delete(Agent).where(
                    Agent.tenant_id == tenant_id,
                    Agent.id == agent.id,
                )
            )
            deleted_ids.append(agent.id)

        if deleted_ids:
            await session.commit()
        return deleted_ids

    async def _refresh_workflow_agents(
        self,
        session: AsyncSession,
        *,
        workflow_id: str,
        spec: WorkflowSpec,
        is_sandbox: bool,
        room_ids_by_key: Mapping[str, str],
        user: User,
        management: Any = None,
        protocol: Any = None,
        broker: Any = None,
    ) -> None:
        """Update workflow-owned agents' lifecycle metadata, compiled instructions, and grants."""
        from switch_core.management.schemas import DefinitionV1

        tenant_id = require_tenant_id()
        rooms_by_key = {r.key: r for r in spec.rooms}
        owned_agents = (
            (
                await session.execute(
                    select(Agent).where(
                        Agent.tenant_id == tenant_id,
                        Agent.owner_id == user.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        for agent in owned_agents:
            md = dict(agent.metadata_) if isinstance(agent.metadata_, dict) else {}
            owner_meta = md.get(WORKFLOW_OWNER_META)
            if (
                not isinstance(owner_meta, dict)
                or owner_meta.get("workflow_id") != workflow_id
            ):
                continue
            updated_owner_meta = {
                **owner_meta,
                "is_sandbox": is_sandbox,
                "workflow_title": spec.title,
            }
            md[WORKFLOW_OWNER_META] = updated_owner_meta
            await session.execute(
                update(Agent)
                .where(Agent.tenant_id == tenant_id, Agent.id == agent.id)
                .values(metadata_=md)
            )

            room_key = str(owner_meta.get("room_key") or "")
            room_spec = rooms_by_key.get(room_key)
            if (
                room_spec is not None
                and management is not None
                and protocol is not None
            ):
                declared = (agent.display_name or agent.name).lower()
                agent_spec = next(
                    (a for a in room_spec.agents if a.name.lower() == declared),
                    room_spec.agents[0] if room_spec.agents else None,
                )
                if agent_spec is not None:
                    instructions = _compile_agent_instructions(
                        agent_spec,
                        room_spec,
                        spec,
                        is_sandbox=is_sandbox,
                        room_ids_by_key=room_ids_by_key,
                    )
                    try:
                        existing_def, _ = await management._owned_definition(
                            session, tenant_id, user.id, agent.id
                        )
                        raw_def = dict(existing_def.definition or {})
                        raw_def["instructions"] = instructions
                        raw_def["provider"] = agent_spec.provider
                        raw_def["auto_approve"] = agent_spec.auto_approve
                        await management.patch_managed_agent(
                            session,
                            tenant_id,
                            user.id,
                            agent.id,
                            definition=DefinitionV1.model_validate(raw_def),
                            desired_state=None,
                            controller_id=None,
                            controller_id_given=False,
                            protocol=protocol,
                            expected_revision=None,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Failed patching managed agent %s during workflow refresh: %s",
                            agent.id,
                            exc,
                        )

        if broker is not None:
            for room_spec in spec.rooms:
                await self._sync_room_agent_grants(
                    session, room_spec=room_spec, user=user, broker=broker
                )
        await session.commit()

    def _publish_change(self, tenant_id: str, user_id: str) -> None:
        if self._user_changes is not None:
            self._user_changes.publish(tenant_id, user_id, ROOM_CHANGE_KIND, None)


def _ready_providers_on_controller(controller: Mapping[str, Any]) -> list[str]:
    """Return provider IDs installed and authenticated (or usable) on `controller`."""
    status = controller.get("status")
    if not isinstance(status, Mapping):
        return []
    raw_providers = status.get("providers")
    if not isinstance(raw_providers, list):
        return []
    authenticated: list[str] = []
    installed_only: list[str] = []
    for entry in raw_providers:
        if not isinstance(entry, Mapping):
            continue
        pid = entry.get("provider")
        if not isinstance(pid, str) or not pid:
            continue
        if not entry.get("installed"):
            continue
        auth = entry.get("auth")
        if auth in ("ok", "authenticated", "ready"):
            authenticated.append(pid)
        elif auth not in ("missing", "error", "failed", "unauthenticated"):
            installed_only.append(pid)
    return authenticated or installed_only


def _compile_room_instructions(
    room_spec: WorkflowRoomSpec,
    spec: WorkflowSpec,
    *,
    is_sandbox: bool,
    room_ids_by_key: Mapping[str, str],
) -> str:
    """Build live `Room.instructions` injected into every agent that joins this room."""
    lines: list[str] = [
        f"Workflow: {spec.title}",
        f"Room: {room_spec.name}",
    ]
    if room_spec.role:
        lines.extend(["", "### Room Behavior", room_spec.role])

    if room_spec.triggers:
        lines.extend(["", "### Triggers"])
        for t in room_spec.triggers:
            if t.kind == "url_pattern" and t.pattern:
                lines.append(f"- Watch for `{t.pattern}` URLs.")
            elif t.kind == "reaction" and t.emojis:
                lines.append(f"- Act when reactions {', '.join(t.emojis)} are added.")
            elif t.kind == "schedule" and t.cron:
                lines.append(f"- Scheduled run: `{t.cron}` ({t.timezone}).")

    if room_spec.skills:
        lines.extend(["", "### Skills & Rules"])
        for skill in room_spec.skills:
            if skill.overrides:
                overrides = ", ".join(
                    f"{k}={v}" for k, v in sorted(skill.overrides.items())
                )
                lines.append(f"- `{skill.id}` ({overrides})")
            else:
                lines.append(f"- `{skill.id}`")

    outbound = [h for h in spec.handoffs if h.from_room == room_spec.key]
    if outbound:
        lines.extend(["", "### Cross-Room Escalations / Handoffs"])
        for h in outbound:
            target_room = next((r for r in spec.rooms if r.key == h.to_room), None)
            target_id = room_ids_by_key.get(h.to_room, "")
            target_label = target_room.name if target_room else h.to_room
            criteria = h.agent_criteria or h.label
            lines.append(
                f"- Escalate to **{target_label}** (`target_room_id`: `{target_id}`) when: {criteria}. "
                "Use the `handoff_to_linked_room` MCP tool with a concise summary and correlation_id."
            )

    if room_spec.connectors:
        active_conns = [c for c in room_spec.connectors if c.tier != "off"]
        if active_conns:
            lines.extend(["", "### Connector Access"])
            for c in active_conns:
                scope_part = f" (scope: {c.scope})" if c.scope else ""
                lines.append(f"- `{c.service}`: {c.tier}{scope_part}")

    if is_sandbox:
        lines.extend(
            [
                "",
                "### Sandbox Safety Mode",
                "This room is an isolated **Sandbox Room**. Unconnected or write-tier connector tools run in "
                "Sample Data / Dry-Run mode and make zero external writes. Respond concisely and follow the "
                "room behavior and handoff rules as you would in production.",
            ]
        )

    return "\n".join(lines).strip()


def _compile_agent_instructions(
    agent_spec: WorkflowAgentSpec,
    room_spec: WorkflowRoomSpec,
    spec: WorkflowSpec,
    *,
    is_sandbox: bool,
    room_ids_by_key: Mapping[str, str],
) -> str:
    """Build dedicated `AGENT.md` instructions for a provisioned workflow agent."""
    header = [
        f"# @{agent_spec.name}",
        "",
        f"You are **@{agent_spec.name}**, a dedicated workflow agent for **{spec.title}** assigned to **{room_spec.name}**.",
        "Always reply concisely in the room using `post_message` (or `send_targeted_message` when addressing a teammate).",
    ]
    if agent_spec.instructions:
        header.extend(["", agent_spec.instructions.strip()])
    body = _compile_room_instructions(
        room_spec,
        spec,
        is_sandbox=is_sandbox,
        room_ids_by_key=room_ids_by_key,
    )
    return "\n".join(header) + "\n\n" + body

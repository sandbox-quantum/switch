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

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.agent_templates import template_kind
from switch_core.chats import MEMBER_CLIENT_TYPE
from switch_core.chats.views import MESSAGE_EVENT_TYPE
from switch_core.connections.loader import CATALOG
from switch_core.connections.loader import Connection as CatalogConnection
from switch_core.db.models import (
    Client,
    ClientRoom,
    Room,
    ServiceConnection,
    Template,
    User,
    WorkflowDraft,
    require_tenant_id,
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
from switch_core.messages.row import message_row, new_event_id
from switch_core.room_service import RoleSpec, RoomCreateConfig, RoomService
from switch_core.user_changes import ROOM as ROOM_CHANGE_KIND
from switch_core.user_changes import UserChangePublisher
from switch_core.workflows.compiler import compile_workflow_to_template_v2
from switch_core.workflows.models import (
    ConnectorStatusView,
    ConnectorTier,
    HandoffTriggerMatchView,
    RoomChannelBinding,
    SandboxEventResult,
    SandboxSweepResult,
    TriggerMatchView,
    WorkflowConnectorSpec,
    WorkflowCounts,
    WorkflowDetailView,
    WorkflowLifecycle,
    WorkflowPromoteResult,
    WorkflowRoomSpec,
    WorkflowRoomView,
    WorkflowSpec,
    WorkflowSpecPatch,
    WorkflowSummaryView,
)
from switch_core.workflows.store import WorkflowDraftStore, WorkflowRevisionConflict

logger = logging.getLogger(__name__)

MAX_ACTIVE_SANDBOX_WORKFLOWS_PER_USER = 10
SWEEP_BATCH_SIZE = 500
WORKFLOW_ROOM_KEY_META = "workflow_room_key"
WORKFLOW_TRIGGERS_META = "workflow_triggers"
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
        return [self._summary_view(row) for row in rows]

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
        await session.execute(
            update(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == require_tenant_id(),
                WorkflowDraft.id == draft.id,
            )
            .values(
                spec_json=final_spec.model_dump(mode="json"),
                compiled_yaml=final_yaml,
            )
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
                    updated_connectors.append(
                        WorkflowConnectorSpec(
                            service=service,
                            tier=tier,
                            scope=scope if scope is not None else existing.scope,
                        )
                    )
                    replaced = True
                else:
                    updated_connectors.append(existing)
            if not replaced:
                updated_connectors.append(
                    WorkflowConnectorSpec(service=service, tier=tier, scope=scope)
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
        draft = await self._require_owned(session, workflow_id, user.id)
        if draft.lifecycle == "live":
            raise WorkflowLiveRoomSweepError(workflow_id)

        rooms = await self._workflows.list_workflow_rooms(session, draft.id)
        if any(not room.is_sandbox for room in rooms):
            raise WorkflowLiveRoomSweepError(workflow_id)

        rooms_swept, total_deleted = await self._sweep_rooms_in_tx(session, rooms)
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
    ) -> WorkflowPromoteResult:
        draft = await self._require_owned(session, workflow_id, user.id)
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

        rooms = await self._workflows.list_workflow_rooms(session, draft.id)
        rooms_by_id = {room.id: room for room in rooms}

        # Step 1: Sweep all sandbox messages before flipping to live.
        _, messages_swept = await self._sweep_rooms_in_tx(
            session, [r for r in rooms if r.is_sandbox]
        )

        # Step 2: Flip rooms in-place (`is_sandbox=False`) & enforce private visibility.
        require_private_room_ids = {
            r.room_id for r in spec.rooms if r.require_private and r.room_id is not None
        }
        for room in rooms:
            values: dict[str, Any] = {"is_sandbox": False}
            if room.id in require_private_room_ids:
                values["read_visibility"] = "private"
            await session.execute(
                update(Room)
                .where(
                    Room.tenant_id == require_tenant_id(),
                    Room.id == room.id,
                )
                .values(**values)
            )

        # Step 3: Transition workflow lifecycle to `live` atomically.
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

        # Optional Step 4: Save reusable Template v2 YAML to workspace templates.
        saved_template_id: str | None = None
        if save_as_template:
            name = (template_name or spec.title).strip()
            if not name:
                raise WorkflowValidationError("Template name must not be empty.")
            tmpl = Template(
                owner_id=user.id,
                name=name,
                description=spec.description or f"Workflow template for {spec.title}",
                kind=template_kind(draft.compiled_yaml),
                read_visibility="public",
                write_visibility="private",
                content=draft.compiled_yaml,
            )
            try:
                saved = await self._templates.create(session, tmpl)
            except TemplateNameTaken as exc:
                raise WorkflowStateError(str(exc), code="template_name_taken") from exc
            saved_template_id = saved.id

        await session.commit()

        # Step 5: Bind requested messaging channels in-place.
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
    ) -> WorkflowDetailView:
        fork = await self._require_owned(session, fork_workflow_id, user.id)
        if fork.lifecycle != "sandbox_fork" or fork.parent_workflow_id is None:
            raise WorkflowStateError(
                "Only a sandbox_fork workflow can be applied back to a live workflow."
            )

        parent = await self._require_owned(session, fork.parent_workflow_id, user.id)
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
        await session.execute(
            update(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == require_tenant_id(),
                WorkflowDraft.id == parent.id,
            )
            .values(
                spec_json=final_live_spec.model_dump(mode="json"),
                compiled_yaml=final_live_yaml,
            )
        )

        # Cleanly sweep and archive the fork's sandbox rooms and mark fork archived.
        fork_rooms = await self._workflows.list_workflow_rooms(session, fork.id)
        sandbox_fork_rooms = [r for r in fork_rooms if r.is_sandbox]
        await self._sweep_rooms_in_tx(session, sandbox_fork_rooms)
        now = datetime.now(UTC)
        for room in sandbox_fork_rooms:
            await session.execute(
                update(Room)
                .where(Room.tenant_id == require_tenant_id(), Room.id == room.id)
                .values(archived_at=now)
            )
        await session.execute(
            update(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == require_tenant_id(),
                WorkflowDraft.id == fork.id,
            )
            .values(lifecycle="archived", updated_at=func.now())
        )
        await session.commit()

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
    ) -> WorkflowSummaryView:
        draft = await self._require_owned(session, workflow_id, user.id)
        if draft.lifecycle == "archived":
            return self._summary_view(draft)

        rooms = await self._workflows.list_workflow_rooms(session, draft.id)
        sandbox_rooms = [r for r in rooms if r.is_sandbox]
        if sandbox_rooms:
            await self._sweep_rooms_in_tx(session, sandbox_rooms)
        now = datetime.now(UTC)
        for room in rooms:
            await session.execute(
                update(Room)
                .where(Room.tenant_id == require_tenant_id(), Room.id == room.id)
                .values(archived_at=now)
            )
        await session.execute(
            update(WorkflowDraft)
            .where(
                WorkflowDraft.tenant_id == require_tenant_id(),
                WorkflowDraft.id == draft.id,
            )
            .values(
                lifecycle="archived",
                revision=WorkflowDraft.revision + 1,
                updated_at=func.now(),
            )
        )
        await session.commit()

        refreshed = await self._require_owned(session, draft.id, user.id)
        self._publish_change(require_tenant_id(), user.id)
        return self._summary_view(refreshed)

    # ── Internal Helpers ─────────────────────────────────────────────────────

    async def _require_owned(
        self, session: AsyncSession, workflow_id: str, owner_id: str
    ) -> WorkflowDraft:
        draft = await self._workflows.get(session, workflow_id)
        if draft is None or draft.owner_id != owner_id:
            raise WorkflowNotFoundError(workflow_id)
        return draft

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

        for room_spec in spec.rooms:
            existing_id = existing_room_ids.get(room_spec.key)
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
        self, session: AsyncSession, rooms: list[Room]
    ) -> tuple[list[str], int]:
        swept: list[str] = []
        total_deleted = 0
        for room in rooms:
            while True:
                batch = await self._messages.delete_room_messages(
                    session, room.id, limit=SWEEP_BATCH_SIZE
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
            swept.append(room.id)
        return swept, total_deleted

    def _summary_view(self, draft: WorkflowDraft) -> WorkflowSummaryView:
        spec = WorkflowSpec.model_validate(draft.spec_json)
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

        room_views: list[WorkflowRoomView] = []
        for rspec in spec.rooms:
            if rspec.room_id and rspec.room_id in rooms_by_id:
                row = rooms_by_id[rspec.room_id]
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

    def _publish_change(self, tenant_id: str, user_id: str) -> None:
        if self._user_changes is not None:
            self._user_changes.publish(tenant_id, user_id, ROOM_CHANGE_KIND, None)

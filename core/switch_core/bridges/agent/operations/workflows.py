"""Workflow and multi-room handoff agent operations.

Exposes:
- `handoff_to_linked_room`: scoped cross-room handoff strictly authorized
  against declared `room_links`, with max hop-depth (`2`) and correlation-ID
  loop protection.
- 6 Switch Buddy workflow tools (`workflow_create_draft`, `workflow_get`,
  `workflow_update_spec`, `workflow_set_connector`, `workflow_sweep_sandbox`,
  `workflow_promote`) delegating directly to the same `WorkflowService` used
  by Gateway REST (`/gateway/workflows/*`).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.bridges.agent.operations.context import (
    get_agent_id,
    get_protocol,
    require_connected_room,
)
from switch_core.bridges.agent.operations.registry import operation
from switch_core.chats.views import MESSAGE_EVENT_TYPE
from switch_core.db.models import (
    Agent,
    Client,
    Message,
    Room,
    TenantMember,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.room_link_store import RoomLinkStore
from switch_core.delivery.room_triggers import (
    WORKFLOW_HANDOFF_KEY,
    TriggerDeduplicator,
)
from switch_core.delivery.router import MessageRouter
from switch_core.messages.row import message_row, new_event_id
from switch_core.workflows.models import (
    ConnectorTier,
    RoomChannelBinding,
    WorkflowSpec,
    WorkflowSpecPatch,
)
from switch_core.workflows.service import (
    WORKFLOW_ROOM_KEY_META,
    WorkflowError,
    WorkflowService,
)

logger = logging.getLogger(__name__)

MAX_HANDOFF_HOP_DEPTH = 2
_HANDOFF_LINKS = RoomLinkStore()
_HANDOFF_DEDUPE = TriggerDeduplicator(window_seconds=600.0)


def _workflow_service() -> WorkflowService:
    service = get_protocol().workflow_service
    if service is None:
        raise ValueError("Switch Workflows service is not enabled on this server.")
    return service


def _message_router() -> MessageRouter:
    router = get_protocol().message_router
    if router is None:
        raise ValueError("Message router is not initialized on this server.")
    return router


async def _owner_for_caller(
    session: AsyncSession, agent_id: str
) -> tuple[Agent, User, bool, bool]:
    """Resolve the calling agent, its owner `User`, and tenant admin/operator flags."""
    tenant_id = require_tenant_id()
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise ValueError("Calling agent could not be found.")
    if not agent.owner_id:
        raise PermissionError("This agent has no owner and cannot manage workflows.")
    owner = await session.get(User, agent.owner_id)
    if owner is None:
        raise PermissionError("The calling agent's owner account no longer exists.")
    membership = (
        await session.execute(
            select(TenantMember).where(
                TenantMember.tenant_id == tenant_id,
                TenantMember.user_id == owner.id,
            )
        )
    ).scalar_one_or_none()
    if membership is None:
        raise PermissionError(
            "The calling agent's owner is not a member of this workspace."
        )
    is_admin = membership.role == "admin"
    is_operator = owner.role == "admin"
    return agent, owner, is_admin, is_operator


def _translate_workflow_error(exc: WorkflowError) -> Exception:
    if exc.status_code == 403:
        return PermissionError(exc.message)
    return ValueError(exc.message)


def _format_handoff_body(
    *,
    source_room_name: str,
    summary: str,
    severity: str | None,
    correlation_id: str,
    hop_depth: int,
) -> str:
    header_parts = [f"[Handoff from {source_room_name}]"]
    if severity:
        header_parts.append(f"[{severity.upper()}]")
    header = " ".join(header_parts)
    return (
        f"{header}\n{summary.strip()}\n\n"
        f"(correlation_id={correlation_id}, hop={hop_depth}/{MAX_HANDOFF_HOP_DEPTH})"
    )


@operation
async def handoff_to_linked_room(
    target_room_key: str,
    summary: str,
    severity: str | None = None,
    source_message_id: str | None = None,
    correlation_id: str | None = None,
    hop_depth: int = 0,
) -> dict[str, Any]:
    """Hand off an escalation or work item from this room to a declared linked room.

    Only rooms with an explicit outbound link (`room_links`) from the caller's
    connected room may be targeted; any undeclared target is refused (403).
    Loop protection caps handoff chains at 2 hops and deduplicates repeated
    handoffs with the same `correlation_id` to the same target room.

    Args:
        target_room_key: Target room's workflow key (e.g. "incident"), room id,
            or exact room name among this room's outbound linked rooms.
        summary: Clear summary of what is being handed off and why.
        severity: Optional severity tag (e.g. "SEV-1", "high").
        source_message_id: Optional event/message id in the source room that
            triggered this handoff.
        correlation_id: Optional stable id for loop deduplication across hops.
            Defaults to `src:<source_message_id>` when `source_message_id` is
            given, or a fresh id otherwise.
        hop_depth: Current hop count of the handoff chain (0 for initial handoff;
            refused once it reaches 2).

    Returns:
        {status, source_room_id, target_room_id, target_room_name, message_id,
        event_id, seq, correlation_id, hop_depth}.
    """
    if not summary or not summary.strip():
        raise ValueError("Handoff summary must not be empty.")
    if hop_depth < 0 or hop_depth >= MAX_HANDOFF_HOP_DEPTH:
        raise ValueError(
            f"Handoff loop guard refused handoff: hop_depth={hop_depth} "
            f"(maximum allowed depth is {MAX_HANDOFF_HOP_DEPTH})."
        )

    agent_id = get_agent_id()
    source_room_id = await require_connected_room()
    protocol = get_protocol()
    router = _message_router()
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        agent = await session.get(Agent, agent_id)
        if agent is None:
            raise ValueError("Calling agent could not be found.")
        source_room = await session.get(Room, source_room_id)
        if source_room is None:
            raise ValueError(f"Source room {source_room_id} not found.")

        outbound = await _HANDOFF_LINKS.list_outbound(session, source_room_id)
        target_room: Room | None = None
        needle = target_room_key.strip()
        for target_id, target_name, _desc, _label in outbound:
            candidate = await session.get(Room, target_id)
            if candidate is None:
                continue
            meta_key = (candidate.metadata_ or {}).get(WORKFLOW_ROOM_KEY_META)
            if needle in {target_id, target_name, meta_key}:
                target_room = candidate
                break

        if target_room is None:
            raise PermissionError(
                f"Target room {target_room_key!r} is not an outbound linked room "
                f"of {source_room.name!r}."
            )

        effective_correlation = (
            correlation_id.strip()
            if correlation_id and correlation_id.strip()
            else (
                f"src:{source_message_id.strip()}"
                if source_message_id and source_message_id.strip()
                else str(uuid.uuid4())
            )
        )

        # Cross-replica Postgres deduplication check for loop protection.
        existing = (
            await session.execute(
                select(Message.id)
                .where(
                    Message.tenant_id == tenant_id,
                    Message.room_id == target_room.id,
                    Message.content["handoff_correlation_id"].astext
                    == effective_correlation,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing is not None or not _HANDOFF_DEDUPE.claim(
            target_room.id, "handoff", f"{tenant_id}:{effective_correlation}"
        ):
            raise ValueError(
                f"Handoff loop guard suppressed duplicate handoff "
                f"(correlation_id={effective_correlation!r}) to {target_room.name!r}."
            )

        client = await session.get(Client, agent.client_id)
        if client is None:
            raise ValueError("Calling agent has no transport client record.")

        next_hop = hop_depth + 1
        event_id = new_event_id()
        body = _format_handoff_body(
            source_room_name=source_room.name,
            summary=summary,
            severity=severity,
            correlation_id=effective_correlation,
            hop_depth=next_hop,
        )
        content: dict[str, Any] = {
            "msgtype": "m.text",
            "body": body,
            WORKFLOW_HANDOFF_KEY: True,
            "handoff_source_room_id": source_room.id,
            "handoff_target_room_id": target_room.id,
            "handoff_correlation_id": effective_correlation,
            "handoff_hop_depth": next_hop,
            **({"handoff_severity": severity} if severity else {}),
            **(
                {"handoff_source_message_id": source_message_id}
                if source_message_id
                else {}
            ),
        }
        msg = message_row(
            room_id=target_room.id,
            event_id=event_id,
            sender_id=client.transport_user_id,
            sender_client_id=client.id,
            sender_name=agent.display_name or agent.name,
            event_type=MESSAGE_EVENT_TYPE,
            content=content,
            client_txn_id=None,
        )
        routed = await router.store(
            session,
            tenant_id=tenant_id,
            room_id=target_room.id,
            transport_room_id=target_room.transport_room_id,
            message=msg,
            attachments=[],
        )
        await session.commit()
        routed.committed()

        return {
            "status": "handed_off",
            "source_room_id": source_room.id,
            "target_room_id": target_room.id,
            "target_room_name": target_room.name,
            "message_id": msg.id,
            "event_id": event_id,
            "seq": routed.seq,
            "correlation_id": effective_correlation,
            "hop_depth": next_hop,
        }


@operation
async def workflow_create_draft(
    spec: dict[str, Any],
    source_template_id: str | None = None,
) -> dict[str, Any]:
    """Create a Spotlight Canvas workflow draft and its isolated sandbox room(s).

    Args:
        spec: Canonical WorkflowSpec dictionary (title, rooms, handoffs, params).
        source_template_id: Optional source template id this draft started from.

    Returns:
        Full WorkflowDetailView dictionary including live sandbox room IDs,
        connector statuses/ceilings, revision, and compiled Template v2 YAML.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    service = _workflow_service()
    tenant_id = require_tenant_id()
    validated = WorkflowSpec.model_validate(spec)

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        _, owner, is_admin, is_operator = await _owner_for_caller(session, agent_id)
        try:
            detail = await service.create_draft(
                session,
                user=owner,
                spec=validated,
                source_template_id=source_template_id,
                is_admin=is_admin,
                is_operator=is_operator,
            )
        except WorkflowError as exc:
            raise _translate_workflow_error(exc) from None
        return detail.model_dump(mode="json")


@operation
async def workflow_get(workflow_id: str) -> dict[str, Any]:
    """Fetch a workflow draft or live workflow by id, including sandbox rooms,
    connector ceilings, provisioned agents, granted connectors, recent sandbox
    messages (with `event_id` and `thread_root_id`), tool-call traces, and
    effective per-agent connector grants.

    Args:
        workflow_id: The workflow's UUID.

    Returns:
        Full WorkflowDetailView dictionary plus `sandbox_conversations`,
        `sandbox_tool_traces`, and `sandbox_effective_grants` keyed by room key.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    service = _workflow_service()
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        _, owner, _, _ = await _owner_for_caller(session, agent_id)
        try:
            detail = await service.get_workflow(
                session, workflow_id=workflow_id, user=owner
            )
            sandbox_conversations = await service.get_sandbox_room_messages(
                session, workflow_id=workflow_id, user=owner, limit=25
            )
            (
                sandbox_tool_traces,
                sandbox_effective_grants,
            ) = await service.get_sandbox_audit_trace(
                session, workflow_id=workflow_id, user=owner, limit=40
            )
        except WorkflowError as exc:
            raise _translate_workflow_error(exc) from None
        payload = detail.model_dump(mode="json")
        payload["sandbox_conversations"] = sandbox_conversations
        payload["sandbox_tool_traces"] = sandbox_tool_traces
        payload["sandbox_effective_grants"] = sandbox_effective_grants
        return payload


@operation
async def workflow_update_spec(
    workflow_id: str,
    expected_revision: int,
    patch: dict[str, Any],
) -> dict[str, Any]:
    """Atomically patch a workflow's rooms, rules, triggers, skills, or handoffs.

    Requires `expected_revision` for optimistic locking so concurrent edits on
    the visual Board and Switch Buddy tool calls never clobber each other.

    Args:
        workflow_id: The workflow's UUID.
        expected_revision: The revision last observed by the caller.
        patch: WorkflowSpecPatch dictionary (title, description, params, rooms, handoffs).

    Returns:
        Updated WorkflowDetailView dictionary with incremented `revision`.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    service = _workflow_service()
    tenant_id = require_tenant_id()
    validated_patch = WorkflowSpecPatch.model_validate(patch)

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        _, owner, is_admin, is_operator = await _owner_for_caller(session, agent_id)
        try:
            detail = await service.update_spec(
                session,
                workflow_id=workflow_id,
                user=owner,
                expected_revision=expected_revision,
                patch=validated_patch,
                is_admin=is_admin,
                is_operator=is_operator,
                broker=getattr(protocol, "service_broker", None),
            )
        except WorkflowError as exc:
            raise _translate_workflow_error(exc) from None
        return detail.model_dump(mode="json")


@operation
async def workflow_set_connector(
    workflow_id: str,
    room_key: str,
    service: str,
    tier: str,
    scope: str | None = None,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """Set a room's connector tier (`off` | `read` | `write` | `destructive`).

    Enforces the owner's connect-level ceiling: requesting `write` or
    `destructive` on a service connected with a Read-only ceiling is refused.

    Args:
        workflow_id: The workflow's UUID.
        room_key: Key of the room in the workflow spec.
        service: Catalog connector slug (e.g. "github", "pagerduty", "datadog").
        tier: One of "off", "read", "write", "destructive".
        scope: Optional resource scope label for the room's connector.
        expected_revision: Optional optimistic-locking revision check.

    Returns:
        Updated WorkflowDetailView dictionary.
    """
    if tier not in ("off", "read", "write", "destructive"):
        raise ValueError(
            f"Invalid tier {tier!r}: expected off, read, write, or destructive."
        )
    agent_id = get_agent_id()
    protocol = get_protocol()
    wf_service = _workflow_service()
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        _, owner, _, _ = await _owner_for_caller(session, agent_id)
        try:
            detail = await wf_service.set_connector(
                session,
                workflow_id=workflow_id,
                user=owner,
                room_key=room_key,
                service=service,
                tier=cast(ConnectorTier, tier),
                scope=scope,
                expected_revision=expected_revision,
                broker=getattr(protocol, "service_broker", None),
            )
        except WorkflowError as exc:
            raise _translate_workflow_error(exc) from None
        return detail.model_dump(mode="json")


@operation
async def workflow_inject_sandbox_event(
    workflow_id: str,
    room_key: str,
    body: str,
    reaction: str | None = None,
) -> dict[str, Any]:
    """Inject a simulated test message (and optional reaction) into a workflow's sandbox room.

    Use this during self-check to exercise triggers, handoffs, and agent replies,
    then call `workflow_get` to inspect `sandbox_conversations` and refine the spec.

    Args:
        workflow_id: The workflow's UUID.
        room_key: Key of the sandbox room (e.g. "reviews", "triage").
        body: Sample event body text (e.g. a PR URL or alert message).
        reaction: Optional emoji reaction to simulate (e.g. "👀", "🚨").

    Returns:
        SandboxEventResult dictionary with matched triggers and handoffs.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    service = _workflow_service()
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        _, owner, _, _ = await _owner_for_caller(session, agent_id)
        try:
            result = await service.inject_sandbox_event(
                session,
                workflow_id=workflow_id,
                user=owner,
                room_key=room_key,
                body=body,
                reaction=reaction,
            )
        except WorkflowError as exc:
            raise _translate_workflow_error(exc) from None
        return result.model_dump(mode="json")


@operation
async def workflow_sweep_sandbox(workflow_id: str) -> dict[str, Any]:
    """Clear all test messages from a workflow's sandbox rooms.

    Refuses any live workflow or non-sandbox room so live history can never be
    swept.

    Args:
        workflow_id: The workflow's UUID.

    Returns:
        {workflow_id, rooms_swept, messages_deleted}.
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    service = _workflow_service()
    tenant_id = require_tenant_id()

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        _, owner, _, _ = await _owner_for_caller(session, agent_id)
        try:
            result = await service.sweep_sandbox(
                session, workflow_id=workflow_id, user=owner
            )
        except WorkflowError as exc:
            raise _translate_workflow_error(exc) from None
        return result.model_dump(mode="json")


@operation
async def workflow_promote(
    workflow_id: str,
    channel_bindings: dict[str, dict[str, Any]] | None = None,
    save_as_template: bool = False,
    template_name: str | None = None,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """Clean up & Go Live: verify connectors, sweep sandbox chatter, promote rooms live, and post kickoffs.

    Refuses promotion if any active connector is unconnected, exceeds its
    connect-time ceiling, or attempts to bind a `require_private` room to a
    public channel.

    Args:
        workflow_id: The workflow's UUID.
        channel_bindings: Optional mapping of room_key -> {bridge_id, channel_type, external_channel_id}.
        save_as_template: Whether to also save the compiled Template v2 YAML to workspace templates.
        template_name: Optional template name when `save_as_template` is true.
        expected_revision: Optional optimistic-locking revision check.

    Returns:
        WorkflowPromoteResult dictionary (`workflow`, `messages_swept`,
        `kickoffs_posted`, `saved_template_id`).
    """
    agent_id = get_agent_id()
    protocol = get_protocol()
    service = _workflow_service()
    tenant_id = require_tenant_id()

    parsed_bindings = {
        key: RoomChannelBinding.model_validate(val)
        for key, val in (channel_bindings or {}).items()
    }

    async with tenant_session(protocol.session_factory, tenant_id) as session:
        _, owner, _, is_operator = await _owner_for_caller(session, agent_id)
        try:
            result = await service.promote(
                session,
                workflow_id=workflow_id,
                user=owner,
                channel_bindings=parsed_bindings,
                save_as_template=save_as_template,
                template_name=template_name,
                expected_revision=expected_revision,
                is_operator=is_operator,
            )
        except WorkflowError as exc:
            raise _translate_workflow_error(exc) from None
        return result.model_dump(mode="json")

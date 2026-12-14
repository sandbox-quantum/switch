"""Typed models for Switch Workflows (Spotlight Canvas).

`WorkflowSpec` is the single canonical representation stored in
`workflow_drafts.spec_json`, compiled to Template v2 YAML, and mutated by both
the Gateway REST API and Switch Buddy tools.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from switch_core.delivery.room_triggers import (
    TriggerKind,
    canonicalize_reaction,
    validate_schedule_trigger,
    validate_url_pattern,
)
from switch_core.rooms_yaml import ParamType

WorkflowLifecycle = Literal["draft", "live", "sandbox_fork", "archived"]
ConnectorTier = Literal["off", "read", "write", "destructive"]
AgentAddressing = Literal["room", "owner", "owner-agents", "anyone"]

RESOURCE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
SERVICE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

MAX_WORKFLOW_ROOMS = 20
MAX_ROOM_AGENTS = 10


class WorkflowParamSpec(BaseModel):
    """Reusable parameter declared on a workflow (preserved for Save as Team Template)."""

    type: ParamType = "string"
    label: str | None = None
    description: str | None = None
    default: str | int | float | bool | None = None
    value: str | int | float | bool | None = None
    enum: list[str] | None = None
    required: bool | None = None


class WorkflowAgentSpec(BaseModel):
    """An agent configured to participate in a workflow room."""

    name: str = Field(min_length=1, max_length=80)
    provider: str = Field(default="claude", min_length=1, max_length=40)
    auto_approve: bool = False
    addressing: AgentAddressing = "room"
    directory: str | None = None
    instructions: str = ""


class WorkflowTriggerSpec(BaseModel):
    """A deterministic trigger attached to a workflow room."""

    kind: TriggerKind
    pattern: str | None = None
    emojis: list[str] = Field(default_factory=list)
    cron: str | None = None
    timezone: str = "UTC"
    label: str | None = None

    @model_validator(mode="after")
    def _validate_trigger(self) -> WorkflowTriggerSpec:
        if self.kind == "url_pattern":
            if not self.pattern:
                raise ValueError("url_pattern trigger requires a non-empty 'pattern'.")
            validate_url_pattern(self.pattern)
        elif self.kind == "reaction":
            if not self.emojis:
                raise ValueError("reaction trigger requires at least one emoji.")
            self.emojis = list(
                dict.fromkeys(canonicalize_reaction(e) for e in self.emojis)
            )
        elif self.kind == "schedule":
            if not self.cron:
                raise ValueError("schedule trigger requires a non-empty 'cron'.")
            validate_schedule_trigger(self.cron, self.timezone)
        return self


class WorkflowSkillSpec(BaseModel):
    """A Switch skill attached to a room's agents with optional rule overrides."""

    id: str = Field(min_length=1, max_length=120)
    overrides: dict[str, Any] = Field(default_factory=dict)


class WorkflowDocSpec(BaseModel):
    """A living room document provisioned alongside the room."""

    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    instructions: str = ""
    template: str = ""


class WorkflowRoleSpec(BaseModel):
    """A human room role assignable during Go Live."""

    name: str = Field(min_length=1, max_length=64)
    instructions: str = ""
    exclusive: bool = False


class WorkflowConnectorSpec(BaseModel):
    """A connector service attached to a room with a bounded 3-tier access level."""

    service: str
    tier: ConnectorTier = "read"
    scope: str | None = None

    @model_validator(mode="after")
    def _validate_service(self) -> WorkflowConnectorSpec:
        if not SERVICE_SLUG_RE.fullmatch(self.service):
            raise ValueError(f"Invalid connector service slug {self.service!r}.")
        return self


class WorkflowRoomSpec(BaseModel):
    """One room inside a single-room or multi-room workflow."""

    key: str
    room_id: str | None = None
    name: str = Field(min_length=1, max_length=200)
    require_private: bool = False
    role: str = ""
    agents: list[WorkflowAgentSpec] = Field(
        default_factory=list, max_length=MAX_ROOM_AGENTS
    )
    triggers: list[WorkflowTriggerSpec] = Field(default_factory=list)
    skills: list[WorkflowSkillSpec] = Field(default_factory=list)
    docs: list[WorkflowDocSpec] = Field(default_factory=list)
    roles: list[WorkflowRoleSpec] = Field(default_factory=list)
    kickoff: str | None = None
    connectors: list[WorkflowConnectorSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_room(self) -> WorkflowRoomSpec:
        if not RESOURCE_KEY_RE.fullmatch(self.key):
            raise ValueError(
                f"Room key {self.key!r} must start with a letter or '_' and "
                "contain only letters, digits, and '_'."
            )
        seen_services: set[str] = set()
        for conn in self.connectors:
            if conn.service in seen_services:
                raise ValueError(
                    f"Room {self.key!r} lists connector {conn.service!r} more than once."
                )
            seen_services.add(conn.service)
        return self


class WorkflowHandoffSpec(BaseModel):
    """A declared directed handoff between two rooms in the same workflow."""

    from_room: str
    to_room: str
    label: str = Field(min_length=1, max_length=240)
    deterministic_reactions: list[str] = Field(default_factory=list)
    agent_criteria: str | None = None

    @model_validator(mode="after")
    def _validate_handoff(self) -> WorkflowHandoffSpec:
        if self.from_room == self.to_room:
            raise ValueError("A handoff cannot target the same room.")
        if self.deterministic_reactions:
            self.deterministic_reactions = list(
                dict.fromkeys(
                    canonicalize_reaction(e) for e in self.deterministic_reactions
                )
            )
        return self


class WorkflowSpec(BaseModel):
    """Canonical structured specification for a Spotlight Canvas workflow."""

    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    params: dict[str, WorkflowParamSpec] = Field(default_factory=dict)
    rooms: list[WorkflowRoomSpec] = Field(min_length=1, max_length=MAX_WORKFLOW_ROOMS)
    handoffs: list[WorkflowHandoffSpec] = Field(default_factory=list)
    buddy_room_id: str | None = None
    verification_scenarios: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_graph(self) -> WorkflowSpec:
        room_keys: set[str] = set()
        for room in self.rooms:
            if room.key in room_keys:
                raise ValueError(f"Duplicate room key {room.key!r}.")
            room_keys.add(room.key)

        seen_edges: set[tuple[str, str]] = set()
        for handoff in self.handoffs:
            if handoff.from_room not in room_keys:
                raise ValueError(
                    f"Handoff source room {handoff.from_room!r} is not in rooms."
                )
            if handoff.to_room not in room_keys:
                raise ValueError(
                    f"Handoff target room {handoff.to_room!r} is not in rooms."
                )
            edge = (handoff.from_room, handoff.to_room)
            if edge in seen_edges:
                raise ValueError(
                    f"Duplicate handoff from {handoff.from_room!r} to {handoff.to_room!r}."
                )
            seen_edges.add(edge)
        return self


class WorkflowSpecPatch(BaseModel):
    """Partial atomic update applied to a workflow under optimistic locking."""

    title: str | None = None
    description: str | None = None
    params: dict[str, WorkflowParamSpec] | None = None
    rooms: list[WorkflowRoomSpec] | None = None
    handoffs: list[WorkflowHandoffSpec] | None = None
    buddy_room_id: str | None = None
    verification_scenarios: list[str] | None = None


class RoomChannelBinding(BaseModel):
    """Optional external channel mapping supplied during Clean up & Go Live."""

    bridge_id: str
    channel_type: Literal["channel_public", "channel_private"] = "channel_private"
    external_channel_id: str | None = None


class WorkflowCounts(BaseModel):
    """Headline counts shown on starter cards, headers, and list views."""

    rooms: int
    agents: int
    skills: int
    handoffs: int


class ConnectorStatusView(BaseModel):
    """Live connection & ceiling status for a connector referenced by a workflow."""

    service: str
    connected: bool
    status: str | None = None
    ceiling: Literal["read", "write"] | None = None
    external_identity: str | None = None
    dry_run: bool


class WorkflowRoomView(BaseModel):
    """Live room state paired with its room key in the workflow spec."""

    key: str
    room_id: str
    name: str
    require_private: bool
    is_sandbox: bool
    bridge_id: str | None = None
    external_channel_id: str | None = None
    channel_type: str | None = None
    message_count: int = 0
    agent_count: int = 0
    agent_ids: list[str] = Field(default_factory=list)
    agent_names: list[str] = Field(default_factory=list)
    granted_connectors: list[str] = Field(default_factory=list)


class WorkflowSummaryRoomView(BaseModel):
    """Compact room summary for workflow listing chips."""

    key: str
    room_id: str | None = None
    name: str
    platform: str = "switch"
    bridge_id: str | None = None
    external_channel_id: str | None = None
    channel_type: str | None = None


class WorkflowSummaryView(BaseModel):
    """Compact workflow listing item."""

    id: str
    owner_id: str
    title: str
    lifecycle: WorkflowLifecycle
    revision: int
    parent_workflow_id: str | None = None
    source_template_id: str | None = None
    group_id: str | None = None
    counts: WorkflowCounts
    room_summaries: list[WorkflowSummaryRoomView] = Field(default_factory=list)
    agent_names: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class WorkflowDetailView(WorkflowSummaryView):
    """Full workflow state returned by create, get, patch, promote, and fork."""

    spec: WorkflowSpec
    compiled_yaml: str
    rooms: list[WorkflowRoomView]
    connectors: list[ConnectorStatusView]


class TriggerMatchView(BaseModel):
    """Serialized deterministic trigger activation from a sandbox sample event."""

    kind: Literal["url_pattern", "reaction"]
    pattern: str | None = None
    url: str | None = None
    reaction: str | None = None
    groups: dict[str, str] = Field(default_factory=dict)
    dedupe_key: str


class HandoffTriggerMatchView(BaseModel):
    """Serialized deterministic reaction handoff activation."""

    from_room: str
    to_room: str
    label: str
    reaction: str
    dedupe_key: str


class SandboxEventResult(BaseModel):
    """Result of injecting a sample event into a sandbox room."""

    workflow_id: str
    room_key: str
    room_id: str
    message_id: str
    event_id: str
    seq: int
    matched_triggers: list[TriggerMatchView] = Field(default_factory=list)
    matched_handoffs: list[HandoffTriggerMatchView] = Field(default_factory=list)


class SandboxSweepResult(BaseModel):
    """Result of sweeping test chatter from a workflow's sandbox rooms."""

    workflow_id: str
    rooms_swept: list[str]
    messages_deleted: int


class WorkflowPromoteResult(BaseModel):
    """Result of Clean up & Go Live."""

    workflow: WorkflowDetailView
    messages_swept: int
    kickoffs_posted: dict[str, str] = Field(default_factory=dict)
    saved_template_id: str | None = None


class WorkflowProvisionedAgentView(BaseModel):
    """One dedicated workflow agent provisioned and joined to a workflow room."""

    room_key: str
    room_id: str
    declared_name: str
    agent_id: str
    agent_name: str
    provider: str
    controller_name: str | None = None
    status: Literal["created", "already_in_room"]


class SandboxAgentsProvisionResult(BaseModel):
    """Result of `POST /gateway/workflows/{id}/sandbox/agents`."""

    workflow_id: str
    controller_id: str
    controller_name: str
    agents: list[WorkflowProvisionedAgentView] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class WorkflowConnectorResourceItem(BaseModel):
    """One selectable resource (e.g. GitHub repo `owner/name`) for a connector."""

    id: str
    label: str
    group: str | None = None


class WorkflowConnectorResourcesView(BaseModel):
    """Selectable resources from a user's connected service account."""

    service: str
    resource_kind: str
    resource_label: str | None = None
    single_group_only: bool = False
    items: list[WorkflowConnectorResourceItem] = Field(default_factory=list)
    hint: str | None = None


class WorkflowExportView(BaseModel):
    """Secret-free portable `.workflow.yaml` export for a workflow."""

    workflow_id: str
    filename: str
    yaml_text: str

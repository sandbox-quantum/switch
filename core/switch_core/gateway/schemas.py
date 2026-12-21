from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from switch_core.addressing import AddressingKind, AddressingPolicy
from switch_core.box_cluster import box_cluster_on
from switch_core.bridges.agent.protocol.types import SUBAGENTS_MAX, OverallStatus
from switch_core.bridges.collaboration.models import (
    BridgeInstallLink,
    ChannelRetirement,
    RetireOutcome,
)
from switch_core.config import DeploymentKind
from switch_core.db.audit import OrganizationIssueKind
from switch_core.db.models import (
    BUDGET_METRICS,
    MAX_BUDGET_AMOUNT,
    MAX_BUDGET_PERIOD_HOURS,
    MAX_MESSAGE_RETENTION_DAYS,
    PER_MODEL_METRICS,
    UsageMetric,
)
from switch_core.names import Name, OneLineName, no_hidden_characters
from switch_core.template_use_cases import USE_CASES, UseCase, is_use_case
from switch_core.text_limits import (
    AgentName,
    Description,
    DocumentContent,
    Instructions,
    ReferenceValue,
)

# ── Rooms ─────────────────────────────────────────────────────────────────────


class RoomRoleSpec(BaseModel):
    """A room-role definition (assumable instruction bundle)."""

    name: str
    instructions: str
    exclusive: bool = False


class RoomRoleDetail(RoomRoleSpec):
    """A room-role with its current live holders (agent names; empty if free).

    A shared (non-exclusive) role may have several concurrent holders; an
    exclusive role has at most one.
    """

    held_by: list[str] = []


class RoomRoleCreateRequest(RoomRoleSpec):
    pass


class RoomRoleUpdateRequest(BaseModel):
    instructions: str | None = None
    exclusive: bool | None = None


class RoomSummary(BaseModel):
    id: str
    name: str
    description: str
    channel_type: str | None
    admin_mode: bool
    agent_count: int
    connected_user_count: int
    connected_user_names: list[str]
    bridge_id: str | None
    bridge_display_name: str | None
    # Bridge platform type (e.g. "slack", "mattermost") when bridged, else null.
    # Stable identifier, unlike the user-chosen display name.
    bridge_type: str | None = None
    # Native deeplink that opens this room's external channel in the messaging
    # app's desktop client (e.g. slack://channel?…, mattermost://…). Null when
    # the room isn't bridged, the bridge isn't running, or the platform has no
    # such scheme. Built by the live collaboration adapter.
    external_channel_url: str | None = None
    # The group this room belongs to, or null if standalone.
    group_id: str | None = None
    group_name: str | None = None
    owner_id: str | None = None
    owner_name: str | None = None
    read_visibility: str = "public"
    write_visibility: str = "public"
    created_at: str
    # When the room last had a message, from any platform, as ISO 8601; null
    # when it has had none. Switch Console orders its room lists by it.
    last_message_at: str | None = None
    # True when the room is archived (hidden from the default active list).
    archived: bool = False
    # Frozen by a workspace admin: read-only until they unfreeze it.
    frozen: bool = False
    # The caller owns the room or is in it (in Switch Console or through a
    # platform account they claimed). An agent of theirs in it doesn't count.
    viewer_is_member: bool = False
    # The caller is one of the room's room admins: the room's owner made them
    # one, and they change it as its owner does.
    viewer_is_room_admin: bool = False
    # A Switch Console chat (made through the chats API): only its members can open it.
    is_console_chat: bool = False
    # Its people (`connected_user_*`) are its Switch members rather than
    # accounts on a messaging app: a Console chat on no app. Lets a client tell
    # a chat with no members from a server too old to count them.
    people_are_members: bool = False
    # What the caller may do with it, so a client offers a change only where
    # the server would allow it. Each flag is the room policy's answer
    # (`room_policy`), asked the same way its route asks it.
    # The operator counts as every room's owner; administering the
    # workspace counts for nothing here. `can_write` (owner or room admin)
    # covers its settings, instructions, roles, group and linked rooms;
    # `can_manage` (owner) covers its access and deleting it and taking the
    # platform channel's name; `can_archive` (owner or room admin) covers
    # archiving it, which older clients read from `can_manage`;
    # `can_manage_admins` (owner) covers choosing its room admins.
    # `can_attach` (anyone in the room) covers attaching a reference,
    # document or package; `can_invite_agents` and `can_add_people` (anyone
    # in the room) cover adding agents and people, though each agent's own
    # addressing policy can still refuse a particular one (`room_invites`);
    # `can_remove_members` (owner or room admin) covers taking them out. No
    # membership flag is ever set on a direct or group conversation, whose
    # platform fixes who is in it. `can_unlink` (owner or room admin) covers
    # unlinking any resource; a resource's own owner may also unlink theirs,
    # which its listing reports. `can_transfer`
    # is `can_manage` for anything but a chat, which stays with its people.
    # `can_change_members` is `can_remove_members`, for Switch Console
    # releases that read one flag for adding and removing members: they offer
    # both only where both are allowed.
    can_write: bool
    can_manage: bool
    can_archive: bool
    can_manage_admins: bool
    can_attach: bool
    can_invite_agents: bool
    can_add_people: bool
    can_remove_members: bool
    can_change_members: bool
    can_unlink: bool
    can_transfer: bool


class RoomAutoRoute(BaseModel):
    """A room's auto-route (`decision/room.py`): `on` is the room's switch,
    the same one `!auto-route` sets; `available` whether it can act in the
    room (the server's flag and the workspace's decision backend), with
    `reason` saying why not and who can fix it; `fallback_agent` the id of
    the room's triage agent, if any, and `fallback_agent_name` its name;
    `assigned_agent` and `assigned_agent_name` the room's One agent, while
    its routing mode is One agent. Deprecated for the room's `routing`, from
    which it is derived: `on` while the mode is Auto-route."""

    on: bool
    available: bool
    reason: str | None
    fallback_agent: str | None
    fallback_agent_name: str | None
    assigned_agent: str | None
    assigned_agent_name: str | None


class RoutingAgentRef(BaseModel):
    id: str
    # Null for an agent that no longer exists.
    name: str | None


class RoomRoutingDetail(BaseModel):
    """A room's routing mode (`decision/routing.py`), the same one `!routing`
    shows and sets. `mode` is what the room follows; `source` whether that is
    its own choice or a default; `agent` the One agent; `fallback_agent` the
    triage agent auto-route uses while the decision service is failing.
    `default_mode` is what the room follows without a choice of its own, and
    `default_source` whose default that is. `available` is whether
    auto-route can act in the room, and `reason` why not (as the older
    `auto_route.available` and `reason`): an Auto-route room acts as
    Follow-ups while it cannot, and setting Auto-route is refused."""

    mode: Literal["auto_route", "follow_ups", "mentions_only", "one_agent"]
    agent: RoutingAgentRef | None
    source: Literal["own", "workspace_default", "server_default"]
    fallback_agent: RoutingAgentRef | None
    default_mode: Literal["auto_route", "follow_ups", "mentions_only"]
    default_source: Literal["workspace_default", "server_default"]
    available: bool
    reason: str | None


class RoomRoutingRequest(BaseModel):
    """`PUT /rooms/{id}/routing`. `default` returns the room to its
    workspace's default. `agent` names the One agent (its name, alias here or
    id), and is required for `one_agent` and refused otherwise."""

    mode: Literal["auto_route", "follow_ups", "mentions_only", "one_agent", "default"]
    agent: str | None = None


class DefaultRoutingRequest(BaseModel):
    """`PUT /decision-settings/default-routing`: the mode rooms in the
    workspace follow until they choose their own; null follows the server's
    default."""

    mode: Literal["auto_route", "follow_ups", "mentions_only"] | None


class DefaultRoutingResponse(BaseModel):
    """The workspace's default routing mode, null while it follows the
    server's, and the server's default (`DECISION_DEFAULT_ROUTING`)."""

    mode: Literal["auto_route", "follow_ups", "mentions_only"] | None
    server_default: Literal["auto_route", "follow_ups", "mentions_only"]


class RoomAutoRouteRequest(BaseModel):
    """`PUT /rooms/{id}/auto-route`, kept for a release: `on` sets the room's
    routing mode to Auto-route, off to Follow-ups. Either field may be left
    out to leave it as it is. `fallback_agent` is the id of an agent in the room (its name
    or alias here is accepted too); null clears it."""

    on: bool | None = None
    fallback_agent: str | None = None


class RoomPerson(BaseModel):
    """A Switch user who takes part in a room."""

    user_id: str
    name: str


class RoomAdminEntry(BaseModel):
    """One of a room's room admins (`RoomAdmin`)."""

    user_id: str
    name: str | None = None
    # Who made them one; null once that person's account is gone.
    granted_by: str | None = None
    granted_at: str


class RoomFreezeState(BaseModel):
    """Since when a room has been frozen. Who froze it and why are filled
    only for a workspace admin."""

    frozen_at: str
    frozen_by: str | None
    reason: str | None


class RoomFreezeRequest(BaseModel):
    """`POST /rooms/{id}/freeze`. The reason is kept for admins and in the
    audit log; the room is only told it was frozen."""

    reason: str


class RoomDetail(RoomSummary):
    transport_room_id: str
    # Deprecated alias of `transport_room_id`, sent for the compatibility
    # window. Connectors are installed copies and only update when someone
    # clicks Update, so both names are carried until the shipped ones have
    # moved. Same value in both; nothing dereferences either.
    matrix_room_id: str
    # The room's room admins, longest-standing first. Only people still in
    # the room are listed.
    room_admins: list[RoomAdminEntry] = []
    # Who the caller could make a room admin: the workspace members who take
    # part in the room, other than its owner and its room admins. Filled
    # only when the caller may choose room admins (`can_manage_admins`).
    room_admin_candidates: list[RoomPerson] = []
    external_channel_id: str | None
    instructions: str | None
    observe_config: dict[str, Any] | None
    agent_ids: list[str]
    agent_statuses: dict[str, str]
    # What each agent runs with in this room in place of its own settings
    # (`model`, `advanced_config`, `instructions`, each only when set), by
    # agent id; an agent that runs here as it does everywhere is left out.
    agent_room_settings: dict[str, dict[str, Any]] = {}
    # The agents whose settings for this room the caller may change
    # (`PUT /rooms/{id}/agents/{agent_id}/settings`): managed agents, for the
    # room's owner or a room admin, or the agent's own owner.
    agent_settings_editable: list[str] = []
    # For each of those agents, its provider's advanced settings a room may
    # set, as `GET /management/advanced-config` describes a field: what the
    # form offers, with a select's choices.
    agent_settings_fields: dict[str, list[dict[str, Any]]] = {}
    roles: list[RoomRoleDetail] = []
    # Agent ids configured to receive `room_join` and `room_leave` events in this room.
    join_event_listeners: list[str] = []
    # ISO timestamp of when the room was archived, or null if active.
    archived_at: str | None = None
    # Set while the room is frozen.
    freeze: RoomFreezeState | None = None
    # What deleting the room will do to its platform channel ("archived",
    # "deleted", "left", "kept"), or null when the room has no channel.
    channel_on_delete: ChannelRetirement | None = None
    # The linked platform channel's name as the bridge last saw it, or null
    # when it has not seen one. A room not named after its channel can take
    # it with `POST /rooms/{id}/sync-name`.
    linked_channel_name: str | None = None
    # Deprecated for `routing`, and derived from it.
    auto_route: RoomAutoRoute
    routing: RoomRoutingDetail


class RoomCreateRequest(BaseModel):
    name: Name
    description: Description
    instructions: Instructions | None = None
    channel_type: str | None = None
    agent_ids: list[str] | None = None
    agent_names: list[str] | None = None
    # Per-agent opt-in: ids (subset of agent_ids) whose subagents to also add.
    include_subagents_for: list[str] | None = None
    # Per-agent opt-in: ids (subset of agent_ids) that should receive
    # `room_join` and `room_leave` events in this room. Others default to off.
    join_event_listeners: list[str] | None = None
    user_names: list[str] | None = None
    bridge_id: str | None = None
    # Opt out of the instance default bridge: create a room with no external
    # channel. Ignored when bridge_id is set.
    internal_only: bool = False
    external_channel_id: str | None = None
    group_id: str | None = None
    # Left out, the room takes it from its channel: a private channel, group
    # or DM makes a private room, anything else a public one.
    read_visibility: str | None = None
    # Accepted from older clients and ignored: a room has no write visibility
    # of its own any more (see `room_policy`).
    write_visibility: str | None = None
    roles: list[RoomRoleSpec] | None = None


class RoomUpdateRequest(BaseModel):
    name: Name | None = None
    description: Description | None = None
    instructions: Instructions | None = None
    admin_mode: bool | None = None
    read_visibility: str | None = None
    # Accepted from older clients and ignored, as on create.
    write_visibility: str | None = None


class RoomSetGroupRequest(BaseModel):
    # The group to move the room into. `null` makes the room standalone.
    group_id: str | None = None


class RoomAgentsRequest(BaseModel):
    agent_ids: list[str]
    # Per-agent opt-in: ids (subset of agent_ids) whose subagents to also add.
    include_subagents_for: list[str] | None = None
    # Per-agent opt-in: ids (subset of agent_ids) that should receive
    # `room_join` and `room_leave` events in this room. Others default to off.
    join_event_listeners: list[str] | None = None


class RoomAgentUpdateRequest(BaseModel):
    # Whether this agent receives `room_join` and `room_leave` events in the room.
    receives_join_events: bool


class RoomAgentSettingsRequest(BaseModel):
    """What an agent runs with in one room in place of its own settings, whole:
    a field left out is the agent's own again, and none at all has it run in
    the room as it does everywhere."""

    model: str | None = None
    advanced_config: dict[str, Any] = {}
    instructions: str | None = None


# The most rooms one bulk request may name. The request is answered once
# every room is done, so its size is how long it runs.
BULK_ROOMS_MAX = 200
# Fewer to delete: each room is emptied one member at a time, and its
# channel may be retired on its platform.
BULK_DELETE_MAX = 25
# The most people one request may add to or take out of a room: one
# platform call each.
ROOM_USERS_MAX = 200


class RoomUsersRequest(BaseModel):
    user_names: list[str] = Field(max_length=ROOM_USERS_MAX)


class RoomUsersRemoved(BaseModel):
    """The room after people were taken out of it, and who did not go:
    `not_in_room`, names nobody in the room goes by; `platform_refused`,
    people the platform would not remove from its channel, who stay in the
    room until someone removes them there."""

    room: RoomDetail
    not_in_room: list[str] = []
    platform_refused: list[str] = []


class RoomObserveRequest(BaseModel):
    observe_config: dict[str, Any]


class BulkDeleteRequest(BaseModel):
    room_ids: list[str] = Field(max_length=BULK_DELETE_MAX)
    # Also archive, delete or leave each room's platform channel, as its
    # platform allows. Off unless asked: deleting a room is often about taking
    # the agents out of a channel people keep using.
    retire_channel: bool = False


class SignOutResponse(BaseModel):
    """A sign-out's answer. `end_session_url` is where the browser goes next
    when the session stood on a WorkOS AuthKit session, to end that too, as
    other applications sharing it do; None for any other sign-in."""

    ok: bool
    end_session_url: str | None


class RoomDeleteResponse(BaseModel):
    ok: bool
    # What became of the room's platform channel; null when the room had none
    # or the caller kept it. `failed` means it is still there and needs
    # removing by hand.
    channel: RetireOutcome | None


class BulkRoomRefusal(BaseModel):
    """A room a bulk action left alone, and why: in the words the route for
    that one room would refuse it with."""

    room_id: str
    reason: str


class BulkDeleteResponse(BaseModel):
    deleted: int
    # Per deleted room id, what became of its platform channel. Rooms without
    # one are absent.
    channels: dict[str, RetireOutcome]
    refused: list[BulkRoomRefusal]


class BulkArchiveRequest(BaseModel):
    room_ids: list[str] = Field(max_length=BULK_ROOMS_MAX)
    # True archives the rooms, False unarchives them.
    archived: bool


class BulkArchiveResponse(BaseModel):
    updated: int
    refused: list[BulkRoomRefusal]


# ── Room groups ───────────────────────────────────────────────────────────────


class RoomGroupDetail(BaseModel):
    id: str
    name: str
    description: str | None
    color: str | None
    parent_group_id: str | None
    # Number of rooms directly assigned to this group (not counting subgroups).
    room_count: int
    created_at: str


class RoomGroupCreateRequest(BaseModel):
    name: Name
    description: str | None = None
    color: str | None = None
    parent_group_id: str | None = None


class RoomGroupAssignRequest(BaseModel):
    # Rooms to (re)assign into the group. Rooms already in another group are
    # moved; rooms already in this group are a no-op.
    room_ids: list[str] = Field(max_length=BULK_ROOMS_MAX)


class RoomGroupAssignResponse(BaseModel):
    assigned: int


class RoomGroupUpdateRequest(BaseModel):
    # All optional. `parent_group_id` is only applied when the key is present in
    # the request body, so callers can reparent to a group, reparent to top-level
    # (`null`), or leave the parent unchanged (omit the key entirely). The
    # endpoint distinguishes these via `model_fields_set`.
    name: Name | None = None
    description: str | None = None
    color: str | None = None
    parent_group_id: str | None = None


# ── Agents ────────────────────────────────────────────────────────────────────


class AgentSuspension(BaseModel):
    """An agent's suspension (`accounts/suspension.py`). `by_role` is who
    made it (`owner`, `admin` or `operator`), which decides who may lift it;
    `with_owner` says it came from suspending the agent's owner, and is lifted
    with theirs."""

    suspended_at: datetime
    reason: str | None
    by_role: str
    with_owner: bool


class AgentSummary(BaseModel):
    # Null unless the agent is suspended.
    suspension: AgentSuspension | None
    id: str
    name: str
    description: str
    # Absolute https URL of the agent's icon, or null when none is set. Null is
    # not an error: the caller renders its own fallback rather than Switch
    # inventing a default, so the fallback can change without a data migration.
    icon_url: str | None = None
    # Human-readable label for the agent, or null when none is set. The caller
    # falls back to `name`, which is the machine identifier the agent is
    # addressed by and stays what every bridge matches on.
    display_name: str | None = None
    connector_type: str
    connection_model: str | None
    tool_count: int
    model_count: int
    owner_id: str | None = None
    owner_name: str | None
    oauth_client_id: str | None
    created_at: str
    # Set when this agent is a child of another (e.g. a Claude Code subagent
    # under the user's main agent). The UI nests children under their parent.
    parent_agent_id: str | None = None
    # `known_agent_type` is set when this agent was registered via
    # `/agents/register` with one of the `known_agents()` specs (e.g. "claude-code").
    # `known_agent_options` is the last validated options payload. Together
    # they let the UI render an "edit options" form against the spec's schema.
    known_agent_type: str | None = None
    known_agent_options: dict[str, Any] | None = None
    # Scoped agent-addressing permissions. null → open (anyone may address the
    # agent); otherwise the allow-list that governs who can. On the summary,
    # not just the detail, so a caller can tell which of someone's agents are
    # owner-restricted without fetching each one — the console warns about
    # exactly that, and per-agent reads would make it a request storm.
    addressing_policy: AddressingPolicy | None = None
    mid_turn_delivery: Literal["steer", "queue"] = "steer"
    # Whether the agent's CLI can take a message into a running turn at all:
    # false where `mid_turn_delivery` changes nothing (every such message
    # waits for the turn to end), null for an agent of no known provider.
    steers_mid_turn: bool | None = None


class AgentToolSummary(BaseModel):
    name: str
    description: str


class AgentModelSummary(BaseModel):
    name: str
    description: str


class AgentRoomMembership(BaseModel):
    """A room the agent belongs to, with the agent's presence status there.

    `status` is the same value the room detail page shows for this agent
    (live / no_session / disconnected / awaiting_manual_poll). `room_role` is
    the room-scoped role the agent currently (live-lease) holds there, or null
    if it holds none.
    """

    room_id: str
    room_name: str
    archived: bool
    status: str
    room_role: str | None
    # Whether the agent has had a turn in this room: someone addressed it there
    # and one of its sessions took the message up.
    answered_here: bool


class AgentRooms(BaseModel):
    """One agent's rooms, as `GET /agents/{agent_id}` lists them in `rooms`."""

    agent_id: str
    rooms: list[AgentRoomMembership]


class AgentSessionDetail(BaseModel):
    """One row of the agent's session table.

    `state` is derived from `lifecycle` + heartbeat freshness:
    - `live`  — heartbeat row within its connection model's TTL
    - `stale` — heartbeat row whose last beat is older than the TTL
    - `open`  — explicit (session_passive) row; liveness is not heartbeat-driven

    A session_addressable agent is only meaningfully attending a room while its
    session is `live`; a `stale` row is a left-over binding, not a live presence.
    `room_id`/`room_name` are null for an always_on agent's room-agnostic row.

    `lifecycle` is `heartbeat` or `explicit` for an `agent_sessions` row,
    `connection` for an agent's own live connection, and `controller` for a
    controller-backed agent's session, which its agent controller (a machine)
    runs; `controller_id` names that controller, and is null otherwise.
    """

    room_id: str | None
    room_name: str | None
    lifecycle: str
    state: str
    last_seen_at: str
    controller_id: str | None


class AgentDetail(AgentSummary):
    agent_type: str
    # Whether the agent may act on its owner's agent management (list the
    # owner's machines and managed agents, create managed agents on them).
    # Only the owner changes it; it matters only where agent management runs.
    can_manage_agents: bool
    integration_profile: dict[str, Any]
    tools: list[AgentToolSummary]
    models: list[AgentModelSummary]
    rooms: list[AgentRoomMembership]
    sessions: list[AgentSessionDetail]
    children: list[AgentSummary]


class AgentCapabilities(BaseModel):
    """What the caller may do with an agent, as the Gateway reports it.

    On Gateway-only models rather than on `AgentSummary`, which the agent
    tools share, so an agent never reads them. Each is decided by the rule its
    route enforces, so no client repeats it.
    """

    # Edit its icon, display name, description and who may address it: its
    # owner or the operator. Only its owner lets more people or agents
    # address it (`can_widen_addressing`).
    can_manage: bool
    # Delete it: its owner or a workspace admin (`authz.can_oversee`).
    can_delete: bool
    # Edit its options: `can_manage`, for an agent Switch Console runs from a
    # spec it knows. Any other agent has no options to edit.
    can_edit_options: bool
    # Change its name: `can_manage`, unless it is a sub-agent, whose name
    # comes from its parent's, or has sub-agents named after it. A sub-agent's
    # display name is still covered by `can_manage`.
    can_rename: bool
    # Hand it to another member: `can_manage`, unless it is tied to its owner
    # by more than its owner id (`accounts/transfer.py`).
    can_transfer: bool
    # Why it can't be handed over, set only when `can_manage` is true and
    # `can_transfer` false. Only its owner is told which services it uses.
    transfer_blocked_reason: str | None


class GatewayAgentSummary(AgentSummary, AgentCapabilities):
    pass


class AgentDevice(BaseModel):
    """The device a managed agent is placed on."""

    id: str
    name: str
    # Whose device it is: two people's devices can share a name, as every
    # Switch Cloud device does.
    owner_name: str
    # Removed from Switch. The agent stays placed on it, and runs nowhere,
    # until its owner moves it.
    removed: bool


class GatewayAgentListEntry(GatewayAgentSummary):
    """A row of the Gateway's agent list: the summary and what the caller may
    do, with where the agent stands now. Only the list carries these: they are
    read for every agent at once, and nothing else that returns an agent shows
    them."""

    # `online` while it holds a live connection or session, or its device
    # runs it; `offline` otherwise; `not_tracked` for an agent that only
    # polls, which holds nothing Switch can see between polls.
    status: OverallStatus
    # Named to the device's owner and to workspace admins, who see every
    # device in the workspace. Null for an agent placed on no device, and for
    # anyone else.
    device: AgentDevice | None


class GatewayAgentDetail(AgentDetail, AgentCapabilities):
    # Its owner only, not an admin: turning on that it may manage its
    # owner's agents.
    can_change_manage_agents: bool
    # Its owner only: letting more people or agents address it. Anyone with
    # `can_manage` may narrow who can.
    can_widen_addressing: bool
    # Granting it service access: its owner only, since a grant is made on
    # the owner's own connections, while service connections are switched on,
    # and for an agent Switch Console runs from a spec it knows, since nothing
    # else would start its service tools. Seeing and revoking the grants it
    # already has needs only the first two.
    can_grant_services: bool
    children: list[GatewayAgentSummary]  # type: ignore[assignment]  # narrows the base type


class NamedEntry(BaseModel):
    """An id a policy names, with the name a person would know it by.

    `name` is null when the id no longer resolves to anything (a deleted
    room, an agent or a chat account that is gone)."""

    id: str
    name: str | None


class AddressingRuleView(BaseModel):
    """One addressing rule with its ids resolved to names. Each dimension is
    "*" (any) or the entries it lists; an empty list matches nobody."""

    rooms: Literal["*"] | list[NamedEntry]
    room_groups: Literal["*"] | list[NamedEntry]
    users: Literal["*"] | list[NamedEntry]
    agents: Literal["*"] | list[NamedEntry]
    owner: bool
    owner_agents: bool
    platform: bool


class AgentAddressing(BaseModel):
    """Who may address an agent, as an agent reads it about itself.

    `rules` is null when the reader is not the agent itself: another agent
    sees which kind of policy it is, not who it names."""

    policy: AddressingKind
    rules: list[AddressingRuleView] | None


class UpdateAddressingPolicyRequest(BaseModel):
    """Set (or clear) an agent's scoped addressing policy.

    ``policy: null`` clears it — the agent becomes open to anyone again."""

    policy: AddressingPolicy | None = None


class UpdateAgentMidTurnDeliveryRequest(BaseModel):
    mid_turn_delivery: Literal["steer", "queue"]


class UpdateAgentCanManageAgentsRequest(BaseModel):
    """Turn an agent's "can manage agents" capability on or off."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool


class UpdateAgentIconRequest(BaseModel):
    """Set (or clear) an agent's icon.

    ``icon_url: null`` clears it — the agent falls back to whatever default the
    caller renders. The field is required rather than defaulted so that
    clearing an icon is always something the client said, never something it
    forgot to send."""

    icon_url: str | None


class AvatarSettingsResponse(BaseModel):
    """Whether this server lets icons drawn by outside avatar services through
    (`THIRD_PARTY_AVATARS_ENABLED`). A client that draws agents itself follows
    it, so turning it off covers the client as well as the bridges."""

    third_party_avatars_enabled: bool


class IconChoicesResponse(BaseModel):
    """One page of generated icons to choose from. `choices` is empty when
    `third_party_avatars_enabled` is false: the server generates none, rather
    than having none to offer."""

    choices: list[str]
    third_party_avatars_enabled: bool


class UpdateAgentDescriptionRequest(BaseModel):
    """Change what an agent is for. A description is required, so a blank one
    is refused rather than stored."""

    description: Description


class RenameAgentRequest(BaseModel):
    """Change an agent's name (the identifier people type and mention) and its
    display name (the label people read) together.

    ``display_name`` is required, like on the display-name route: send the
    current one to keep it, and null or a blank string to clear it, so a
    rename never leaves the label behind by accident."""

    name: AgentName
    display_name: str | None


class RenameAgentResponse(BaseModel):
    """The renamed agent, plus what the rename could not do.

    `bridge_failures` names each chat platform that could not be updated: the
    rename stands, and that platform catches up when its bridge next starts.
    `templates_mentioning_old_name` lists saved templates whose text still
    says the old name."""

    agent: GatewayAgentSummary
    old_name: str
    bridge_failures: list[str]
    templates_mentioning_old_name: list[str]


class DeleteAgentResponse(BaseModel):
    """`bridge_cleanup_failures` names each chat platform whose clean-up
    failed; the agent is deleted regardless, and the platform finishes the
    clean-up when its bridge next starts."""

    ok: bool
    bridge_cleanup_failures: list[str]


class UpdateAgentDisplayNameRequest(BaseModel):
    """Set (or clear) an agent's human display name.

    ``display_name: null`` (or a blank string) clears it — the agent falls back
    to its identifier. The field is required rather than defaulted so that
    clearing a display name is always something the client said, never
    something it forgot to send."""

    display_name: str | None


class KnownAgentType(BaseModel):
    key: str
    connector_type: str
    tool_count: int
    options_schema: dict[str, Any]


class RegisterKnownAgentRequest(BaseModel):
    agent_type: str
    name: AgentName
    description: Description
    # Optional at registration: an agent may be given its icon later, and a
    # re-registration that omits it keeps whatever icon the agent already has
    # rather than clearing it.
    icon_url: str | None = None
    # Optional at registration, and re-registration that omits it keeps
    # whatever the agent already has, exactly like `icon_url`.
    display_name: str | None = None
    options: dict[str, Any] = {}
    overwrite: bool = False


class BulkSubagentSpec(BaseModel):
    """One Claude Code subagent to register under a parent agent.

    `subagent_name` is the bare Claude Code subagent identifier (the `name`
    frontmatter field, used for the `--agent <name>` launch flag); the Switch
    agent name is derived server-side as `<parent-name>.<subagent_name>`.
    """

    subagent_name: str
    description: Description


class RegisterKnownSubagentsRequest(BaseModel):
    """Register many Claude Code subagents under one parent agent.

    Session-authed counterpart of the agent-bridge `register-known-bulk`
    endpoint: the caller must own the parent. `options` is the shared base
    applied to every subagent (the per-subagent `subagent_name` is merged on
    top); when omitted, each subagent inherits the parent's `channels_enabled`
    and `repo_dir`.
    """

    agent_type: str
    parent_agent_id: str
    options: dict[str, Any] = {}
    subagents: list[BulkSubagentSpec] = Field(max_length=SUBAGENTS_MAX)
    overwrite: bool = False


class BulkRegisterResult(BaseModel):
    subagent_name: str
    name: str
    id: str
    api_key: str


class RegisterKnownSubagentsResponse(BaseModel):
    results: list[BulkRegisterResult]


class UpdateAgentOptionsRequest(BaseModel):
    """Full-replacement update of a known-agent's options.

    The body must contain every option the spec defines (no partial merge).
    The new options are validated against the spec's `options_schema`, and
    the agent's `integration_profile` is rebuilt from them — keeping the
    two consistent the same way `register-known` does at registration.
    """

    options: dict[str, Any]


class RegisterOtherAgentRequest(BaseModel):
    name: AgentName
    description: Description
    icon_url: str | None = None
    display_name: str | None = None
    overwrite: bool = False


class RegisterAgentResponse(BaseModel):
    id: str
    api_key: str
    oauth_client_id: str | None = None


# ── API Keys ────────────────────────────────────────────────────────────────


API_KEY_DEFAULT_LIFETIME_DAYS = 90
API_KEY_MAX_LIFETIME_DAYS = 365


class CreateApiKeyRequest(BaseModel):
    label: str
    expires_in_days: (
        Annotated[int, Field(ge=1, le=API_KEY_MAX_LIFETIME_DAYS)] | Literal["never"]
    ) = Field(
        default=API_KEY_DEFAULT_LIFETIME_DAYS,
        description=(
            "Days until the key stops working, at most "
            f"{API_KEY_MAX_LIFETIME_DAYS}, or `never` for a key that does not "
            "expire."
        ),
    )


class ApiKeyDetail(BaseModel):
    id: str
    label: str
    type: str
    # The start of the key's hash, not of the key: a fingerprint to tell keys
    # apart by, which gives away nothing of the secret to whoever reads it.
    key_prefix: str
    created_at: str
    expires_at: datetime | None
    owner_id: str
    owner_name: str
    # The agent that signs in with it, by its name now: an agent key's label is
    # the name it registered under. Null for any other key, and for an agent
    # key whose agent is gone.
    agent_id: str | None
    agent_name: str | None
    # What the caller may do with it: reveal and copy it, their own only; and
    # delete it, their own, or as an admin anyone's key for adding agents,
    # unless an agent still holds it (`authz.can_delete_api_key`).
    can_reveal: bool
    can_delete: bool


class CreateApiKeyResponse(BaseModel):
    id: str
    label: str
    key: str
    created_at: str
    expires_at: datetime | None


class RevealKeyResponse(BaseModel):
    key: str


# ── Collaborations ───────────────────────────────────────────────────────────


class BridgeDetail(BaseModel):
    bridge_id: str
    bridge_type: str
    display_name: str
    status: str
    agent_greetings_enabled: bool
    is_default: bool
    # Registered by the deployment's own setup step rather than by a person.
    # See `BridgeCreateRequest.preconfigured`.
    preconfigured: bool
    room_count: int
    created_at: str
    # Link that opens this bridge's workspace in its messaging app, built by
    # the live adapter. None when the bridge is not running, or the platform
    # offers no such link. Never carries a credential — only ids that the
    # platform already puts in its own URLs.
    home_url: str | None = None
    # One-click links that add this bridge's app to a chat, from the live
    # adapter. Empty when the bridge is not running or the platform has no such
    # link, in which case installation stays a documented manual flow.
    install_links: list[BridgeInstallLink] = Field(default_factory=list)
    # What those links do not cover, in the platform's own terms — the kinds of
    # chat that have to be joined by hand. None when there is nothing to add.
    install_note: str | None = None
    # Something only the platform's side can fix, found while the bridge runs
    # — an approval withdrawn, the app blocked by the organisation's admin — in
    # plain words for a banner on the connection. None while nothing is known
    # to be wrong, or the bridge is not running.
    attention: str | None = None
    # The button that resolves `attention`, when there is one Switch offers:
    # a new link of the account from its phone, `link_again` to the server's
    # own app, `link_again_own_daemon` to the workspace's own daemon the
    # connection uses (`own_bridge_id` on the link). None for a note resolved
    # some other way, and while there is none.
    attention_action: Literal["link_again", "link_again_own_daemon"] | None = None
    # The email of the account the connection makes a bot per agent with
    # (Zulip's agent bots owner), for an admin; None when it makes none, or to
    # anyone else.
    agent_bots_owner: str | None = None
    # Whether the workspace chooses, here, which of the platform's teams the
    # connection's app is in (the distributed Teams app); see
    # `/collaborations/{id}/teams`. False while the bridge is not running.
    team_placement_supported: bool = False
    # Whether the platform can create a channel from Switch at all, and whether
    # an operator permits this connection to. The two are separate so a UI can
    # tell "your organisation turned this off" (changeable here) from "Telegram
    # has no such call" (not changeable anywhere) — the first is a disabled
    # switch you can flip, the second a disabled switch with a reason.
    channel_creation_supported: bool = True
    channel_creation_enabled: bool = True
    # Why a new channel cannot be made here yet even so — a Teams connection
    # with no default team — or None; said where a room would make one.
    channel_creation_blocker: str | None = None
    # Whether a new room here can have a private channel, and whether that
    # channel needs the person asking to have linked their account on the
    # platform, through which Switch puts them in it (on Teams, as its owner).
    # Lets a room form offer "New private channel" from the server rather than
    # a list of its own.
    private_channels_supported: bool = True
    private_channel_needs_linked_account: bool = False
    # Whether a new public channel here has the person asking put in it, when
    # they have a confirmed linked account on the platform. It is made without
    # them when they have none. False on Teams, where it would add them to the
    # whole team.
    public_channel_adds_creator: bool = False
    # Why no existing channel can be bound to a room by id on this connection,
    # or None when one can. Set for a connection whose chats arrive only one
    # way, so the room form can say so instead of offering the choice.
    channel_ids_refused: str | None = None
    # Whether the platform has a user directory Switch can search. False where
    # the only people Switch can name are those who have spoken to it, which
    # makes "pick yourself from the directory" an empty list on a connection
    # nobody has used yet — a question worth not asking rather than asking
    # badly.
    directory_search_supported: bool = True
    # What the account search can find a person by on this connection, as its
    # field's placeholder ("Your name or handle"). Only what really matches:
    # Slack offers email only when the app may read addresses.
    directory_search_hint: str
    # Whether this connection receives its platform's events on an address of
    # its own, and that address — the one the operator gives the platform. The
    # address is None where the deployment has not set `MESSAGING_PUBLIC_URL`,
    # which is then what stands between this connection and its events.
    receives_webhooks: bool = False
    webhook_url: str | None = None
    # The commands a person is told to type here, keyed by command name, as
    # this platform spells them, with `{agent}` (an agent's name) and `{code}`
    # (a link code) left for the client to fill in. Clients show these rather
    # than keeping a per-platform list of their own.
    commands: dict[str, str]
    # Whether deleting it keeps its rooms in Switch, no longer linked to the
    # platform, with their messages up to then deleted 30 days later, rather
    # than deleting them: a Signal connection stored by an earlier release,
    # which can't be changed into one this release runs, only deleted.
    keeps_rooms_on_delete: bool
    # What the caller may do with it: change its settings, Teams placement
    # and confirmation rules, or delete it — a workspace admin. That chats
    # still connected through it must be disconnected first is answered when
    # it is deleted.
    can_manage: bool
    can_delete: bool


class BridgeUpdateRequest(BaseModel):
    # All optional so a caller can change one without restating the others; a
    # request that sets none changes nothing rather than silently resetting
    # a field it did not mention.
    agent_greetings_enabled: bool | None = None
    channel_creation_enabled: bool | None = None
    # See `BridgeCreateRequest.preconfigured`. Settable afterwards so the setup
    # step can mark a connection it registered before the field existed.
    preconfigured: bool | None = None
    # Merged over the stored config, not substituted for it, so changing one
    # setting does not mean re-sending the platform's secrets. The merged
    # result is validated against the bridge type's schema before it is kept,
    # and the bridge is restarted so the change actually takes effect.
    connection_config: dict[str, object] | None = None


class BridgeTypeInfo(BaseModel):
    key: str
    # How a person names the platform ("Microsoft Teams"). Clients label the
    # platform with this rather than keeping a list of names of their own.
    display_name: str
    # The platform's page under the messaging-apps docs, or None where there
    # is none yet.
    docs_slug: str | None
    # The platform's logo as SVG markup, or None where the adapter ships none.
    # Draw it as an image (a data: URL), never inline it into a page.
    icon_svg: str | None
    # Whether connections of this type receive their events over HTTP on an
    # address of their own (`/messaging/bridges/<id>/events`), which the operator has to
    # give the platform.
    receives_webhooks: bool
    # For a type that receives webhooks, whether this server has a public
    # address for the platform to send them to (`MESSAGING_PUBLIC_URL`):
    # without one its connections show no address and refuse to start. None
    # for a type that receives none.
    public_address: bool | None
    config_schema: dict[str, Any]
    # Whether this platform can create channels at all. Read from the adapter
    # class, so it is answerable before any connection of this type exists —
    # which is exactly when the registration form needs it.
    channel_creation_supported: bool = True
    # Likewise for its user directory: read here because the connect flow has
    # to decide whether to offer the "which account is you" step for a
    # connection that does not exist yet.
    directory_search_supported: bool = True


class BridgeCreateRequest(BaseModel):
    bridge_type: str
    display_name: str
    connection_config: dict[str, object]
    # Nominate this bridge as the one new rooms land on when none is named.
    # Set by the headless standalone bootstrap so a fresh deployment bridges
    # rooms out of the box.
    set_as_default: bool = False
    # Whether this connection may create channels on the platform. Defaults on
    # to keep existing callers behaving as they did; registration rejects it
    # for a platform that cannot, rather than storing a claim it cannot honour.
    channel_creation_enabled: bool = True
    # Registered by the deployment's own setup step rather than by a person.
    # Set by a deployment's setup step for a connector it bundles,
    # so onboarding telemetry measures a person connecting their platform
    # rather than the deployment booting. Everyone else leaves it off.
    preconfigured: bool = False


class IdentityClaimant(BaseModel):
    """A Switch user who says a platform account is theirs."""

    user_id: str
    user_name: str
    # False for a claim made before accounts had to confirm their links
    # (CHOO-3881). It still counts, and its owner is asked to confirm it.
    verified: bool
    # Whether the caller may drop this claim: their own, or anyone's for an
    # admin.
    can_unlink: bool


class LinkPromptSummary(BaseModel):
    """The message Switch sent the account alongside a code (CHOO-4121),
    offering numbers to tap."""

    # The number to show the Switch user: tapping it in the message confirms
    # the link. Only ever on the response that issued it, like the code.
    number: int
    sent: bool
    # Why no message went out, in words to show beside the code, when `sent`
    # is false.
    unavailable_reason: str | None
    # A web link that opens the message on the platform, when it went out and
    # the platform can link to it.
    link: str | None


class LinkCode(BaseModel):
    """A one-time code that confirms a link when posted from the account."""

    code: str
    expires_at: datetime
    # Its lifetime when issued, so a client can count down on its own clock
    # rather than compare `expires_at` with a clock that may be wrong.
    expires_in_seconds: int
    # How to post it on this platform, in Markdown. The platforms differ in
    # which messages reach Switch at all, so this is the bridge's to say.
    instructions: str
    # Set when the caller asked for a prompt (`wants_prompt`): the quicker way
    # to confirm, with the code as its fallback. Null for a caller that did
    # not ask, which has no way to show the number.
    prompt: LinkPromptSummary | None = None


class LinkRequestSummary(BaseModel):
    """A link waiting for the platform account to confirm it."""

    user_id: str
    # Only for the Switch user being linked, and only on the response that
    # issued it: the code is not stored, so a lost one is replaced, not shown
    # again. An admin linking someone else never gets one.
    code: LinkCode | None


class ExternalUserSummary(BaseModel):
    id: str
    bridge_id: str
    external_user_id: str
    external_username: str
    # When Switch first saw this account, so a client waiting for someone to
    # say hello to the bot can tell a new arrival from the people it knew.
    first_seen_at: str
    # How to name the person, as the platform's adapter names them, and
    # whether `external_username` is a handle of theirs. False where Switch
    # made the handle up (a Telegram account with no username): show
    # `display_name` alone, never `@external_username`. Left at the username
    # where the bridge is not running to ask.
    display_name: str | None = None
    has_handle: bool = True
    # Everyone who has claimed this platform account. A list, not one user:
    # claiming is not exclusive, so an account shared by several Switch users
    # satisfies an owner rule for any of them.
    claimed_by: list[IdentityClaimant] = []
    # Set on the response to a claim that is waiting for the account to
    # confirm it, which counts for nothing until it does.
    link_request: LinkRequestSummary | None = None


class DirectoryUserSummary(BaseModel):
    """Someone found in the messaging platform's own directory, and whether
    Switch already knows them."""

    external_user_id: str
    username: str
    display_name: str
    email: str | None = None
    # False where `username` is a handle Switch made up for a person the
    # platform gave none (a Telegram account without a username): shown by
    # `display_name` alone, never as `@username`.
    has_handle: bool = True
    # Set when this person has already spoken on the bridge and so has an
    # ExternalUser row; claiming reuses it rather than creating a duplicate.
    known_external_user_id: str | None = None
    # Who has already claimed this account. Shown so a picker can say the
    # account is spoken for, not to stop anyone else claiming it too.
    claimed_by: list[IdentityClaimant] = []


class DirectorySearchResponse(BaseModel):
    """Who a search turned up, and which of the two possible sources answered.

    `source` is not decoration. A platform whose directory cannot be searched
    falls back to the accounts Switch has already seen, which is a genuinely
    narrower answer: someone who has never spoken is absent from it, and a
    caller that presented it as a whole-workspace search would be telling the
    user that person does not exist. `note` carries the platform's own
    explanation, for showing alongside the results rather than instead of them.
    """

    source: Literal["directory", "known"]
    note: str | None = None
    users: list[DirectoryUserSummary] = []


class ClaimIdentityRequest(BaseModel):
    """Claim a platform identity for a Switch user.

    `external_user_id` is the platform's own id (a Slack `U…`, a Mattermost
    user id), not an `ExternalUser.id` — that row may not exist yet for
    someone who has never posted, and is created on demand.
    """

    external_user_id: str
    username: str
    # Omitted means "claim it for me"; only an admin may claim on behalf of
    # someone else.
    user_id: str | None = None
    # That the caller knows the link will wait for the account to confirm it
    # (CHOO-3881). A Console from before then leaves it out and would report
    # a link that does not count as made, so its claim is answered with a 409
    # whose text carries the code, which it shows. One for someone else is
    # refused while the link needs confirming, since that text would show the
    # code to the wrong person.
    expects_confirmation: bool = False
    # That the caller can show the number from a prompt (CHOO-4121), so Switch
    # should message the account one alongside the code. Left out by a Console
    # from before then, whose user would be sent numbers they cannot match.
    wants_prompt: bool = False


class IssueLinkCodeRequest(BaseModel):
    """Asking for a fresh link code. The body is optional: a Console from
    before prompts sends none."""

    # As on `ClaimIdentityRequest`.
    wants_prompt: bool = False


class LinkedIdentity(BaseModel):
    """One platform identity claimed by a Switch user."""

    id: str
    bridge_id: str
    bridge_display_name: str
    bridge_type: str
    external_user_id: str
    external_username: str
    # How to name the account: the person's name as the platform shows it,
    # and whether `external_username` is a handle of theirs rather than one
    # Switch made up (a Telegram account without a username), which is then
    # never shown as `@external_username`.
    external_display_name: str
    has_handle: bool
    # False for a link made before accounts had to confirm them: it works,
    # and Console asks its owner to confirm it.
    verified: bool
    # When the link started counting. Confirming an older link later leaves
    # this where it was: the link counted all along.
    linked_at: datetime
    # Whether a request to confirm this older link is waiting for the account:
    # a code issued, and neither used nor cancelled. The pending list leaves
    # such requests out, so this is how a client confirming one sees it end
    # without the link ending too (a wrong number tapped, say).
    awaiting_confirmation: bool


class PendingIdentity(BaseModel):
    """A platform account waiting to confirm a link to the signed-in user.

    It counts for nothing yet. No code is listed, because none is stored:
    asking for one issues a fresh one.
    """

    id: str
    bridge_id: str
    bridge_display_name: str
    bridge_type: str
    external_user_id: str
    external_username: str
    # As on `LinkedIdentity`.
    external_display_name: str
    has_handle: bool
    # Who started it, when that was someone else (an admin); null when it was
    # the user themselves or the admin has since been deleted.
    requested_by_name: str | None
    # When the last code issued stops working; null when none has been issued,
    # as for a link an admin started.
    code_expires_at: datetime | None


class UnconfirmedLink(BaseModel):
    """A link made before links needed confirming. It counts until its owner
    confirms it, or an admin requires them to."""

    id: str
    external_user_id: str
    external_username: str
    user_id: str
    user_name: str


class UnconfirmedLinkRef(BaseModel):
    # The `ExternalUser` row id and the Switch user, as `UnconfirmedLink` names
    # them.
    id: str
    user_id: str


class RequireConfirmationRequest(BaseModel):
    """The older links an admin was shown and agrees to stop trusting."""

    links: list[UnconfirmedLinkRef]


class RequireConfirmationResult(BaseModel):
    # How many links stopped counting and now wait for their owners' codes.
    moved: int


class VerifyIdentitySessionRequest(BaseModel):
    """Confirm a link with the platform account's own session token."""

    token: str


# ── Auth ─────────────────────────────────────────────────────────────────────


class LoginRequest(BaseModel):
    email: str
    password: str


class UserResponse(BaseModel):
    id: str
    name: str
    email: str
    role: str
    created_at: str


PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_BYTES = 72


def _bcrypt_sized_validator(password: str) -> str:
    if len(password.encode()) > PASSWORD_MAX_BYTES:
        raise ValueError(f"Password must be at most {PASSWORD_MAX_BYTES} bytes.")
    return password


# Every password the server is asked to store: long enough to mean something,
# and no longer than the 72 bytes bcrypt reads. bcrypt 4 ignores the rest, so a
# longer password would be stored as its first 72 bytes; bcrypt 5 raises.
Password = Annotated[
    str,
    StringConstraints(min_length=PASSWORD_MIN_LENGTH),
    AfterValidator(_bcrypt_sized_validator),
]

# The address an account is created with, trimmed, lowercased and
# shape-checked, so the same address arriving through signup or the admin user
# list resolves to one account, not near-duplicates. Login does not use it: an
# account whose address does not fit the shape must still be able to sign in.
Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        to_lower=True,
        max_length=320,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    ),
]


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: Password


class UpdateMeRequest(BaseModel):
    """The signed-in person's own profile fields. Only the name, for now: the
    email is the sign-in identity and changes through the account's provider."""

    model_config = ConfigDict(extra="forbid")
    name: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=255),
        AfterValidator(no_hidden_characters),
    ]


class DeleteAccountRequest(BaseModel):
    """The account's own email, typed by the person as their confirmation:
    an SSO account has no password to ask for."""

    email: str
    # Delete with the account the organizations only the person is in
    # (`accounts/own_organizations.py`). Older clients don't send it, and
    # keep those organizations as before.
    delete_organizations: bool = False
    # Also erase all messages and attachments the person sent across their
    # workspaces instead of keeping them under "Former member".
    delete_messages: bool = False


class DeleteAccountProgress(BaseModel):
    """`DELETE /auth/me`: `finished` (and `ok`, which older clients read) once
    the account is deleted and signed out. With `progress=1`, a deletion still
    removing the account's cloud machine answers `finished: false`, `waiting`
    saying what it waits on, having deleted nothing yet; asking again carries
    on. `end_session_url`, once finished, is where the browser goes next when
    the session stood on a WorkOS AuthKit session, to end it there too
    (`SignOutResponse`)."""

    ok: bool
    finished: bool
    waiting: str | None
    end_session_url: str | None


class StartOverResponse(BaseModel):
    """`POST /auth/me/start-over` and `POST /auth/me/reset-test-account`:
    `finished` once the account is wiped and signed out; otherwise `waiting`
    says what it waits on, to ask again. `end_session_url`, once finished,
    is where the browser goes next when the session stood on a WorkOS
    AuthKit session, to end it there too (`SignOutResponse`)."""

    finished: bool
    waiting: str | None
    end_session_url: str | None


class OwnOrganizationOut(BaseModel):
    id: str
    name: str
    workspaces: list[str]


class AccountDeletionCheck(BaseModel):
    """Whether `DELETE /auth/me` would go ahead now. `refusal` is the sentence
    it would refuse with, saying what to do first, or None. `machine` is the
    cloud machine the deletion removes with the account, for the dialog to
    name it: `box` (a Switch Cloud box), `cloud_machine` (a v1 machine), or
    None when there is none. `moved_recently`: the person moved from a v1
    machine to a box and the copy kept from before the move still exists; it
    is deleted too."""

    refusal: str | None
    machine: Literal["box", "cloud_machine"] | None = None
    # How many: a person has a box in each workspace they use (a v1 machine is one).
    machines: int = 0
    moved_recently: bool = False
    # The organizations only the person is in, which deleting with
    # `delete_organizations` deletes too, and what that would refuse with.
    # `refusal` is for a deletion that keeps them.
    organizations: list[OwnOrganizationOut] = []
    refusal_with_organizations: str | None = None


class SignupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: Email
    password: Password
    display_name: (
        Annotated[
            str,
            StringConstraints(strip_whitespace=True, min_length=1, max_length=255),
            AfterValidator(no_hidden_characters),
        ]
        | None
    ) = None


class SignupMachine(BaseModel):
    status: Literal["starting", "unavailable"]
    reason: str | None


class TenantMembershipResponse(BaseModel):
    """One tenant the caller belongs to, and their role in it.

    The body of `GET /tenants`, and — as a list — the body of the 409
    `_resolve_tenant_id` raises when there is no tenant claim to bind and
    several memberships to choose from: the same question asked at a
    different moment (`docs/old/multi-tenancy-phase2-tenants.md`, §4 and §7).
    """

    id: str
    slug: str
    name: str
    # The role the caller acts with here: an organization's `org_admin` is
    # reported as at least `admin` of each of its workspaces, membership row
    # or not.
    role: str
    organization_role: str | None
    # None only for a workspace from before organizations that no migration
    # has given one yet.
    organization_id: str | None
    # When the workspace was archived, None while it is not. Only its
    # organization's `org_admin`s, and the operator, are told of one: nobody
    # else may enter it (`workspace_archive.py`).
    archived_at: str | None


class OrganizationWorkspaceResponse(TenantMembershipResponse):
    """One of the organization's workspaces, as its Workspaces page lists it:
    when it was made, how many people, agents and rooms it has, each counted
    as its own list counts them, and the names of its admins by membership.
    The organization's `org_admin`s administer every workspace and are not
    among them."""

    created_at: str
    users: int
    agents: int
    rooms: int
    admins: list[str]
    # Whether the caller may archive it now, and why not when they may not;
    # restoring an archived one is any of the organization's admins'.
    can_archive: bool
    archive_blocked_reason: str | None
    can_restore: bool


class WorkspaceAdminsRequest(BaseModel):
    """Who should be a workspace's admins among its members who are not its
    organization's `org_admin`s; every other such member becomes a member."""

    user_ids: list[str]


class WorkspaceAdminsResponse(BaseModel):
    """A workspace's admins by membership once chosen, by name, its
    organization's `org_admin`s left out."""

    id: str
    name: str
    admins: list[str]


class WorkspaceArchiveResponse(BaseModel):
    """A workspace archived or restored: when it was archived, None once
    restored."""

    id: str
    name: str
    archived_at: str | None


class WorkspaceCountsResponse(BaseModel):
    """How many people and agents one workspace the caller may enter has, as
    its members list and agents list show them. The body of
    `GET /tenants/counts`, one per workspace."""

    id: str
    users: int
    agents: int


class CurrentTenantResponse(TenantMembershipResponse):
    """The tenant this request is bound to. `administers` is whether the
    caller may manage it — an `admin` membership, `org_admin` of its
    organization, or the operator bit, which no membership role shows.
    `can_delete` is whether they may delete it (`authz.can_delete_workspace`):
    by their own admin membership, never the server's default workspace.
    `can_manage_data_protection` is whether they may set its messages to be
    deleted, list the people seen in it and erase them: by their own admin
    membership too (`authz.admin_by_own_membership`); reading and clearing
    its retention window takes `administers` only. `members_from_directory`
    says whether its organization's members come from a directory
    (`OrganizationDirectory.keeps_members_of`). Then its workspaces and their
    members are not changed here."""

    administers: bool
    can_delete: bool
    can_manage_data_protection: bool
    members_from_directory: bool


class TenantCreateRequest(BaseModel):
    name: OneLineName


class OrganizationCreateRequest(BaseModel):
    name: OneLineName
    # The first workspace's name; the organization's when left out.
    workspace_name: OneLineName | None = None


class OrganizationSummary(BaseModel):
    """One organization the caller belongs to, and their role in it."""

    id: str
    slug: str
    name: str
    role: str


class OrganizationWithoutWorkspace(BaseModel):
    """An organization the caller is still a member of, though in none of
    its workspaces, which they may leave."""

    id: str
    name: str


class LeavingOrganization(BaseModel):
    """The organization a leave preview is for."""

    id: str
    name: str


class LeavingHeir(BaseModel):
    """Who receives what the person leaving owns in a workspace."""

    id: str
    name: str
    email: str


class LeavingWorkspace(BaseModel):
    """A workspace leaving the organization takes the person out of, and who
    receives what they own there: None when nobody does, and it stays
    theirs."""

    id: str
    name: str
    handed_over_to: LeavingHeir | None


class LeavingBelongings(BaseModel):
    """What the person owns in those workspaces (`member_belongings.Belongings`):
    `agents` (by name), `machines` (devices) and `cloud_boxes` are deleted
    only when they confirm it (`delete_owned`); `service_connections` go
    with any leave; `handed_over` counts, by kind, what passes to the heirs;
    `rooms_kept` counts the chats they started, which stay as they are, with
    the people in them, for the organization's admins to manage."""

    agents: list[str]
    machines: int
    cloud_boxes: int
    service_connections: int
    handed_over: dict[str, int]
    rooms_kept: int


class LeavePreviewResponse(BaseModel):
    """What leaving an organization would do now, changing nothing.
    `linked`: its members are kept in WorkOS, so leaving it also takes the
    person out of the organization there, and in every product that shares
    it (Switch Trust). `refusal`: why leaving would be refused now, as
    `POST /organizations/{id}/leave` would say it, or None."""

    organization: LeavingOrganization
    linked: bool
    workspaces: list[LeavingWorkspace]
    belongings: LeavingBelongings
    refusal: str | None


class LeftDeleted(BaseModel):
    """What leaving deleted at the person's confirmation (`delete_owned`)."""

    agents: int
    machines: int
    cloud_boxes: int


class LeaveOrganizationResponse(BaseModel):
    """The organization was left. `warning`: what could not be finished
    everywhere, for the person to see; `deleted`: what went at their
    confirmation, None without one."""

    ok: bool
    warning: str | None
    deleted: LeftDeleted | None


class CurrentOrganizationResponse(BaseModel):
    """The bound workspace's organization, and the caller's role in it: None
    for the platform operator there on the operator flag alone.
    `members_from_directory`: its members and `org_admin`s come from a
    directory kept outside Switch (`OrganizationDirectory.keeps_members_of`);
    `directory_takes_changes`: changes made here to them, and to its name,
    are made there too (`OrganizationDirectory.sends_changes_for`)."""

    id: str
    slug: str
    name: str
    role: str | None
    members_from_directory: bool
    directory_takes_changes: bool
    # Whether the caller is its `org_admin`, and whether they may manage its
    # members and read its issues: its `org_admin`, or the platform operator
    # while it has none, to make one.
    administers: bool
    can_manage_members: bool


class OrganizationIssueDetail(BaseModel):
    """Something in the organization that needs an admin's attention now
    (`organization_issues.py`): its kind, the workspace it is in (None for
    the organization's own), and the agents it names, if any."""

    kind: OrganizationIssueKind
    workspace_id: str | None
    workspace_name: str | None
    agents: list[str]


class OrganizationAuditEventDetail(BaseModel):
    """An organization audit event, with the people it names resolved to
    names: an actor or a target removed since, or never a member (the platform
    operator), is not on the organization's member list to look up."""

    id: str
    occurred_at: str
    actor_user_id: str | None
    actor_name: str | None
    action: str
    target_type: str
    target_id: str | None
    target_name: str | None
    details: dict[str, Any] | None


class OrganizationCreateResponse(BaseModel):
    """A new organization and its first workspace, which the session is now
    bound to."""

    organization: OrganizationSummary
    workspace: TenantMembershipResponse


class WorkspaceCreateRequest(BaseModel):
    name: OneLineName


class TenantDeleteRequest(BaseModel):
    # The workspace's name, typed by the person deleting it.
    name: str


class TenantRenameRequest(BaseModel):
    name: OneLineName


class OrganizationRenameRequest(BaseModel):
    name: OneLineName


class OrganizationRenameResponse(BaseModel):
    id: str
    name: str


class TenantRenameResponse(BaseModel):
    id: str
    name: str


class SessionStateUser(BaseModel):
    id: str
    name: str
    email: str
    # The deployment operator (`users.role == "admin"`), who administers every
    # workspace and the deployment-wide user list.
    is_operator: bool
    # On Core's Switch operator list (`visibility/operators.py`), the only
    # thing that admits someone to the hosted operator routes. Never derived
    # from `is_operator`. A hint for showing Hosted in the web's navigation:
    # each operator route still checks the list itself. Left out of the answer
    # without a box cluster.
    hosted_operator: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SessionStateResponse(BaseModel):
    """Where this session stands with respect to workspaces — the body of
    `GET /auth/session`, readable before any workspace is selected.

    `state` mirrors what tenant resolution would do with this session's claim
    on any other request:

    - "ready": a workspace resolves, and it is `tenant`.
    - "needs_selection": the caller belongs to at least one workspace but the
      session resolves none — no claim with several memberships, or a claim
      naming a workspace they no longer belong to. Selecting one of `tenants`
      (`POST /tenants/{id}/switch`) fixes it.
    - "needs_workspace": no memberships at all. Creating a workspace (when
      `can_create_workspace`) or accepting an invitation fixes it.
    """

    user: SessionStateUser
    tenant: TenantMembershipResponse | None
    tenants: list[TenantMembershipResponse]
    state: Literal["ready", "needs_selection", "needs_workspace"]
    # Whether the caller may create a new organization with its first
    # workspace (`POST /organizations`, and `POST /tenants` before it).
    can_create_workspace: bool
    # Whether the caller may add a workspace to the bound workspace's
    # organization (`POST /organizations/current/workspaces`): its
    # `org_admin`, within their allowance. False with no workspace bound, in a
    # linked organization, or under `one_organization_one_workspace`.
    can_add_workspace: bool
    # Whether no organization may get another workspace from the caller
    # (`GATEWAY_ONE_ORGANIZATION_ONE_WORKSPACE`), whichever organization they
    # run: `can_add_workspace` answers for the bound one alone.
    one_workspace_per_organization: bool
    # Whether an invitation addressed to an e-mail is sent there, or only
    # minted for the admin to share.
    invite_email_enabled: bool
    # Whether the caller may set up the deployment's connector apps
    # (`gateway/connector_apps.py`): the platform operator, or an `org_admin`
    # of the deployment's only organization (`auth.deployment_manager`).
    can_manage_connector_apps: bool
    # Whether those apps are set up in the dashboard by the admins of the
    # deployment's organization, which has exactly one; with several, only
    # the platform operator sets them up, with `switch-connector-apps`
    # (`auth.connector_apps_in_dashboard`). Says, to someone who may not,
    # whom to ask.
    connector_apps_in_dashboard: bool
    # Whether a new organization is created in the account every product
    # sharing the WorkOS environment has (`members_service.py`), with one
    # workspace, under that account's naming rules.
    organizations_in_directory: bool
    # Switch Trust's web app, which the product switcher opens
    # (`SwitchConfig.trust_app_url`).
    trust_url: str
    # Where the dashboard's Contact support dialog sends what people write
    # (`GATEWAY_SUPPORT_EMAIL`), on Switch Cloud, where the dialog is; None
    # elsewhere. The dialog names it when it cannot send.
    support_email: str | None = None
    # Whether the caller's organizations in that account couldn't be read, so
    # creating one isn't offered until they can (`can_create_workspace`).
    organizations_unreadable: bool
    # Whether the caller, in no workspace yet, is already in an organization
    # in that account that Switch doesn't follow yet: creating one is
    # refused, and onboarding says why.
    in_unfollowed_organization: bool
    # Whether the caller has been shown the "Free Beta for Switch Cloud"
    # dialog, by the dashboard or Switch Console (`gateway/free_beta.py`).
    free_beta_seen: bool


MAX_INVITATION_USES = 100


class OrganizationInvitationCreateRequest(BaseModel):
    """Someone to invite to an organization kept in a directory, which sends
    the invitation: they join it, and its one workspace, by accepting."""

    email: Email
    role: Literal["member", "org_admin"] = "member"


class OrganizationInvitationResponse(BaseModel):
    """An invitation to the organization, as the directory has it: `role` in
    Switch's terms, `state` the directory's (pending, accepted, revoked,
    expired). `accept_url` is the link the directory's e-mail carries, while
    the invitation is pending, for the admin to share themselves."""

    id: str
    email: str
    role: Literal["member", "org_admin"]
    state: str
    created_at: datetime
    expires_at: datetime
    accept_url: str | None = None


# An organization invite link (`gateway/organization_invite_links.py`): fewer
# uses and a shorter life than a workspace link, since redeeming one adds the
# person to the organization's directory, and Switch Trust with it.
MAX_ORGANIZATION_LINK_USES = 50
MAX_ORGANIZATION_LINK_HOURS = 24 * 30
MAX_ORGANIZATION_LINK_DOMAINS = 10


class OrganizationInviteLinkCreateRequest(BaseModel):
    """A link that adds whoever redeems it to an organization whose members
    its directory keeps, as a Member. `allowed_domains`, when given, are the
    email domains it is good for."""

    expires_in_hours: int = Field(default=168, gt=0, le=MAX_ORGANIZATION_LINK_HOURS)
    uses_remaining: int = Field(default=10, ge=1, le=MAX_ORGANIZATION_LINK_USES)
    allowed_domains: list[str] | None = Field(
        default=None, max_length=MAX_ORGANIZATION_LINK_DOMAINS
    )


class OrganizationInviteLinkResponse(BaseModel):
    """An organization invite link as its admins see it: never its token."""

    id: str
    uses_remaining: int
    allowed_domains: list[str] | None
    created_by: str
    # The maker's name, or None for an account since deleted.
    created_by_name: str | None
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None


class OrganizationInviteLinkCreateResponse(OrganizationInviteLinkResponse):
    # The plaintext token, here only (`InvitationStore.create`).
    token: str


class InvitationCreateRequest(BaseModel):
    role: str = "member"
    # None mints a shareable link; set, the invitation is addressed to one
    # email and accepting it with any other is refused.
    email: str | None = None
    # Bounded above as well as below: `timedelta` raises `OverflowError` past
    # roughly 2.4e9 hours, so an unbounded value turns a bad request into a 500.
    # A year is well beyond any legitimate invitation's life.
    expires_in_hours: int = Field(default=168, gt=0, le=8760)
    # Capped so a shareable link cannot be made effectively unlimited: a link
    # that leaks keeps admitting strangers until it runs out.
    uses_remaining: int = Field(default=1, ge=1, le=MAX_INVITATION_USES)

    @field_validator("email")
    @classmethod
    def _address_shaped(cls, value: str | None) -> str | None:
        # Not full RFC 5322: enough that what is stored, compared against a
        # signed-in account and put in a To header is one plausible address.
        if value is None:
            return None
        address = value.strip().lower()
        local, at, domain = address.partition("@")
        if (
            not at
            or not local
            or "." not in domain
            or "@" in domain
            or len(address) > 320
            or any(c.isspace() or not c.isprintable() for c in address)
        ):
            raise ValueError("Not an e-mail address")
        return address


class InvitationAcceptRequest(BaseModel):
    # In the body rather than the path: a URL travels through proxy logs,
    # browser history and `Referer` headers, and this one is a bearer
    # credential.
    token: str


class InvitationAcceptResponse(TenantMembershipResponse):
    """The workspace an accepted invitation is for, and the caller's standing
    there. `already_member`: they were in it already with a role at least the
    invitation's, so nothing changed and nothing was spent."""

    already_member: bool


class InvitationPreviewResponse(BaseModel):
    """What an invitation is to, for the person about to accept it: nothing
    beyond these."""

    workspace_name: str
    # None only for a workspace from before organizations.
    organization_name: str | None
    role: str
    # An organization invite link: what they join is the organization, and
    # the workspace is only where they land in it.
    joins_organization: bool


class AddressedInvitation(BaseModel):
    """An invitation waiting for the signed-in caller, as they are shown it.

    What an invitee needs to decide, and no more: the workspace, the role it
    would grant, until when, and who sent it. Never the token.
    """

    id: str
    tenant_id: str
    tenant_slug: str
    tenant_name: str
    role: str
    expires_at: str
    invited_by: str
    created_at: str


class AddressedInvitationAcceptRequest(BaseModel):
    tenant_id: str
    invitation_id: str


class AuditEventDetail(BaseModel):
    id: str
    occurred_at: str
    actor_user_id: str | None
    action: str
    target_type: str
    target_id: str | None
    details: dict[str, Any] | None


class NamedAuditEventDetail(AuditEventDetail):
    """An audit entry with the names of the workspace's members."""

    # The workspace's own members only; never an operator.
    actor_name: str | None = None
    target_name: str | None = None


class JoinDomainDetail(BaseModel):
    domain: str
    created_by: str
    created_at: str


class JoinDomainsResponse(BaseModel):
    """The domains a workspace is open to, and whether the caller could add
    theirs.

    An admin may open a workspace only to the domain of their own address, so
    `own_domain` is the one domain they could add, and `own_domain_refusal`
    says why they cannot when they cannot — a public e-mail provider's domain,
    say. Already being open to it is not a refusal; it is in `domains`.
    """

    domains: list[JoinDomainDetail]
    own_domain: str
    own_domain_refusal: str | None


class JoinDomainCreateRequest(BaseModel):
    domain: str


class JoinableTenant(BaseModel):
    """A workspace the signed-in caller may join because of their address's
    domain, as they are shown it."""

    tenant_id: str
    tenant_slug: str
    tenant_name: str
    # None only for a workspace from before organizations.
    organization_name: str | None
    domain: str


class InvitationDetail(BaseModel):
    id: str
    role: str
    email: str | None
    expires_at: str
    uses_remaining: int
    revoked_at: str | None
    created_by: str
    created_at: str


class InvitationCreateResponse(InvitationDetail):
    # The plaintext token. Present only here — see
    # `InvitationStore.create`, which is the one call that can hand it back.
    token: str
    # What happened to the e-mail, so the admin knows whether to share the
    # link themselves: "not_requested" when the invitation names no address,
    # "not_configured" when this server has no mail relay, "failed" when the
    # relay refused or could not be reached, "sent" otherwise.
    email_delivery: Literal["sent", "not_configured", "failed", "not_requested"]


class MemberDetail(BaseModel):
    """One person in a workspace's roster.

    `via_organization` marks an organization's `org_admin` who holds no
    membership row here: listed as `admin`, because that is what they act
    as, and changed or removed only through the organization's members.
    """

    user_id: str
    name: str
    email: str
    role: str
    created_at: str
    # The agent-registration bootstrap owner: kept in the roster, never a
    # person to add to a chat.
    service_account: bool
    organization_role: str | None
    via_organization: bool
    # What the caller may do with this member (`authz.can_change_workspace_member`):
    # an admin of the workspace, their own row included, never on an
    # organization admin's; and not the workspace's last admin, nor making the
    # registration service account an admin, nor removing it from the
    # default workspace. That someone still owning agents can't be removed is
    # checked when it is asked.
    can_change_role: bool
    # Why not, set only when the caller administers the workspace and the
    # flag beside it is false for one of the reasons above.
    change_role_blocked_reason: str | None
    can_remove: bool
    remove_blocked_reason: str | None
    # Whether the caller may hand them something they own: a member of the
    # workspace by their own membership, and not the caller.
    can_receive_transfer: bool


class UsageTotalResponse(BaseModel):
    """One consumer's total of one metric over the requested window.

    `client_name` and `client_type` are null when the client has since been
    deleted; what it spent still counts against the workspace.
    """

    metric: str
    client_id: str
    client_name: str | None
    client_type: str | None
    model: str
    amount: int


class MemberUpdateRequest(BaseModel):
    role: str


class OrganizationMemberWorkspace(BaseModel):
    """One of the organization's workspaces someone holds a membership in, and
    their role there."""

    id: str
    name: str
    role: str
    archived: bool
    # Why they can't be removed from it, whoever asks: set only for the
    # agent-registration service account in the default workspace.
    remove_blocked_reason: str | None


class OrganizationMemberAddRequest(BaseModel):
    """Someone already in the organization, added to one of its workspaces."""

    user_id: str
    role: Literal["admin", "member"]


class OrganizationMemberDetail(BaseModel):
    user_id: str
    name: str
    email: str
    role: str
    created_at: str
    # What could not be revoked at a vendor when a demotion took away what
    # they held in workspaces they were in only as `org_admin`.
    warning: str | None
    # The account agents added with the shared registration token are owned
    # by: not a person, and never an admin of anything.
    service_account: bool
    # What the caller may do with them, their own row included:
    # `can_change_role` for whoever passes the role route's gate, the
    # operator restoring an `org_admin` included;
    # `can_grant_org_admin` too, unless the organization's members come from
    # a directory Switch cannot change; `can_remove` for its `org_admin` only.
    # Neither for the last `org_admin`, which the `_blocked_reason` beside
    # each says. Someone still in a workspace, and a directory that wants a
    # sign-in first, are answered when it is asked.
    can_change_role: bool
    change_role_blocked_reason: str | None
    can_grant_org_admin: bool
    can_remove: bool
    remove_blocked_reason: str | None


class OrganizationMemberListEntry(OrganizationMemberDetail):
    """`OrganizationMemberDetail`, with the organization's workspaces the
    person holds a membership in, as the Users page lists them. An
    `org_admin` in none is in the organization as a whole."""

    workspaces: list[OrganizationMemberWorkspace]


class OrganizationMemberUpdateRequest(BaseModel):
    role: Literal["org_admin", "member"]


class OidcLoginOptionView(BaseModel):
    id: str
    label: str


class AuthConfigResponse(BaseModel):
    # Read unauthenticated by the login page to decide which login methods to
    # show. `oidc_provider_label` is the button text (e.g. "Okta").
    #
    # Nothing version-related may be added here: this is the one gateway
    # response served without a session, and version disclosure is
    # authenticated everywhere (CHOO-1865).
    password_login_enabled: bool
    # Sign-up that lands the account in a workspace, which Console offers.
    signup_enabled: bool
    # Whether the web dashboard's sign-in page offers sign-up too, behind
    # `hosted_agents`: also under "open" sign-up, where the account
    # starts in no workspace and the dashboard has it create one.
    web_signup_enabled: bool
    account_deletion_enabled: bool
    test_account_reset_enabled: bool
    oidc_enabled: bool
    oidc_provider_label: str | None
    # The sign-in buttons for the OIDC provider (`id`, `label`); empty for one
    # button labelled `oidc_provider_label`.
    oidc_login_options: list[OidcLoginOptionView]
    # Whether `/auth/oidc/login` can hand the sign-in back to an app listening
    # on this computer (`return_to`), so the app may use the system browser.
    oidc_browser_handoff: bool
    # Whether `/auth/oidc/login?screen_hint=sign-up` opens the identity
    # provider on its sign-up screen (true for WorkOS AuthKit; false for
    # generic OIDC, which ignores `screen_hint`).
    oidc_sign_up_screen: bool
    # Who `/auth/oidc/login` signs people in through: "workos" for WorkOS
    # AuthKit's own hosted sign-in, which takes `authkit_provider` and which
    # Switch Console may show in a window of its own; "oidc" for a generic
    # OIDC provider; None when the server has no browser sign-in.
    sign_in_provider: Literal["oidc", "workos"] | None
    # Where a first sign-in lands (`SwitchConfig.gateway_signup_mode`), so the
    # page can say whether signing in also creates an account of your own.
    signup_mode: Literal["default_tenant", "invite_only", "open"]
    # Whether this server reports product telemetry, so a client reporting
    # through it (the web dashboard) sends nothing when it does not, and which
    # kind of server it is (`SwitchConfig.deployment_kind`), so Switch Console
    # can tell Switch Cloud from a server someone runs.
    telemetry_enabled: bool
    deployment_kind: DeploymentKind
    # The web apps besides the dashboard that a single sign-on started with
    # `next` set to an address under one of them lands back in: every URL an
    # plug-in installed in any workspace is served at (`plugins/urls.py`), so an app
    # not listed can say signing in that way lands on the dashboard. Where
    # each app is served, not secret.
    client_app_urls: list[str]


class ContractRangeResponse(BaseModel):
    """The revisions of one contract this server implements and still handles."""

    speaks: int
    accepts: int


class ServerDeclaration(BaseModel):
    """What switch-core says about itself to an authenticated client.

    `version` is null when switch-core cannot read its own version. Null means
    unknown and must be rendered as such — never as current.
    """

    version: str | None
    contracts: dict[str, ContractRangeResponse]


class SessionUserResponse(UserResponse):
    """The authenticated user, plus what the server is (CHOO-1865).

    The server's declaration rides the session response rather than sitting on
    an endpoint of its own, because the authentication surface is deliberately
    frozen — never versioned, permanently backward-compatible, and excluded
    from `gateway-api`. That makes it the one path guaranteed to work, so a
    client can always get far enough in to be told what is wrong. A compat
    check must not depend on the thing whose compatibility is in question.
    """

    server: ServerDeclaration
    # Whether the account has a password of its own to change. False for one
    # made through single sign-on, which signs in without one. Added later and
    # defaulted, so the frozen authentication surface stays compatible.
    has_password: bool = True
    # The id this person's telemetry is reported under on this server
    # (`telemetry/pseudonyms.py`), so Switch Console reports theirs under the
    # same; None while the server reports nothing. Added later and defaulted,
    # as above.
    telemetry_user_id: str | None = None
    # Whether the account has proved it owns its address
    # (`gateway/email_verification.py`), which accepting an invitation sent
    # to it and joining a workspace by its domain require. Added later and
    # defaulted, as above.
    email_verified: bool = False


class SignupResponse(SessionUserResponse):
    machine: SignupMachine


# ── References ──────────────────────────────────────────────────────────────


class ReferenceDetail(BaseModel):
    id: str
    owner_id: str
    owner_name: str | None = None
    # Whether the owner is still in the workspace (a member, or an org_admin
    # of its organization); false when they have left, or there is none. Only
    # the platform operator can change what a former member still owns.
    owner_in_workspace: bool
    read_visibility: str
    write_visibility: str
    type: str
    name: str
    description: str
    # Null when `can_read` is false: what is in it is withheld.
    instructions: str | None
    value: dict[str, Any] | None
    attached_rooms_count: int = 0
    # Of `attached_rooms_count`, rooms the caller may not read, which are
    # never named to them. Counted only for whoever may manage the resource
    # (`gateway/resource_rooms.py`); for anyone else those rooms are left out.
    hidden_rooms_count: int = 0
    packages: list[str] = []
    created_at: str
    # Resolved server-side, unfiltered by the type's visibility: the caller can
    # already read the raw slug. Null when the slug resolves to no type at all.
    type_display_name: str | None = None
    # What the caller may do with it (`switch_core.authz`). `can_read`: what
    # is in it came with it, and its own page opens for them — true wherever it
    # is returned whole, false only where that is withheld. Its owner, an
    # admin, and anyone when it is publicly readable read it; so does whoever
    # may read a room it is attached to, or a package that shares it
    # (`can_read_in_package`). Only a package's list withholds it: someone
    # else's private item in it, which the package's owner cannot share.
    # `can_edit`: change it — its owner, an admin, or anyone when it is
    # publicly writable. `can_manage`: delete it, change who may see or edit
    # it, transfer it — its owner or an admin.
    can_read: bool
    can_edit: bool
    can_manage: bool


class ReferenceCreateRequest(BaseModel):
    read_visibility: str = "private"
    write_visibility: str = "private"
    type: str
    name: Name
    description: Description
    instructions: Instructions
    value: ReferenceValue


class ReferenceUpdateRequest(BaseModel):
    read_visibility: str | None = None
    write_visibility: str | None = None
    name: Name | None = None
    description: Description | None = None
    instructions: Instructions | None = None
    value: ReferenceValue | None = None


class ReferenceDeleteResponse(BaseModel):
    deleted_id: str
    detached_room_ids: list[str]
    affected_package_ids: list[str] = []


class ReferenceTypeInfo(BaseModel):
    """A type a user may pick, built-in or user-defined.

    The owner pair is the disclosure that makes user-authored types safe to
    offer: a type's instructions are prose every agent in a room is told to
    follow, so the picker names who wrote them. Both are null for a built-in.
    Visibility is not part of picking a type and stays off this shape.
    """

    type: str
    display_name: str
    instructions: str
    value_schema: dict[str, Any]
    value_hint: str
    is_builtin: bool
    owner_id: str | None
    owner_name: str | None


class ReferenceTypeDetail(BaseModel):
    """A stored reference type the caller may read, for the management list,
    with what they may do to it. Never a built-in."""

    type: str
    display_name: str
    instructions: str
    value_schema: dict[str, Any]
    value_hint: str
    is_builtin: bool
    owner_id: str
    owner_name: str | None
    read_visibility: str
    write_visibility: str
    shadowed_by_builtin: bool
    created_at: str
    # As on `ReferenceDetail`. A built-in is never listed here, so never
    # offered for editing.
    can_edit: bool
    can_manage: bool


class ReferenceTypeCreateRequest(BaseModel):
    type: str
    display_name: str
    instructions: str
    value_hint: str
    read_visibility: str = "private"
    write_visibility: str = "private"


class ReferenceTypeUpdateRequest(BaseModel):
    """A partial update. The slug is immutable, so a body carrying `type` is a
    422 rather than a silently ignored field."""

    model_config = {"extra": "forbid"}

    display_name: str | None = None
    instructions: str | None = None
    value_hint: str | None = None
    read_visibility: str | None = None
    write_visibility: str | None = None


class ReferenceTypeDeleteResponse(BaseModel):
    deleted_type: str


class ResourceRoom(BaseModel):
    room_id: str
    room_name: str
    # Whether the caller may unlink the resource from this room: they take
    # part in it, or are a tenant admin.
    can_unlink: bool


# ── Linked rooms ───────────────────────────────────────────────────────────


class LinkedRoomDetail(BaseModel):
    target_room_id: str
    target_room_name: str
    target_room_description: str
    label: str


class InboundLinkedRoomDetail(BaseModel):
    source_room_id: str
    source_room_name: str
    source_room_description: str
    label: str


class LinkedRoomCreateRequest(BaseModel):
    target_room_id: str
    label: str


class RoomGraphNode(BaseModel):
    id: str
    name: str
    description: str
    # The group this room is directly assigned to, or null if standalone.
    # The frontend resolves the top-level ancestor (via `groups`) for colouring.
    group_id: str | None = None


class RoomGraphLink(BaseModel):
    source_room_id: str
    target_room_id: str
    label: str


class RoomGraphGroup(BaseModel):
    # The group tree, flattened. The frontend walks `parent_group_id` up to the
    # root to colour each room by its top-level ancestor group.
    id: str
    name: str
    color: str | None
    parent_group_id: str | None


class RoomGraphResponse(BaseModel):
    rooms: list[RoomGraphNode]
    links: list[RoomGraphLink]
    groups: list[RoomGraphGroup] = []


# ── Ecosystem graph ──────────────────────────────────────────────────────────


class EcosystemNode(BaseModel):
    # `id` is unique within the graph; `kind` discriminates the node type so
    # the frontend can colour/size/route accordingly. Keep this generic — new
    # entity kinds (rooms, users, …) can be added without a new shape.
    id: str
    kind: str  # "switch" | "agent_type" | "agent" | "bridge"
    label: str
    sublabel: str = ""
    # Set on agent nodes only when the `ecosystem.show_owners` feature flag is
    # ON; otherwise omitted so the frontend "Show owners" toggle has nothing to
    # reveal.
    owner_name: str | None = None


class EcosystemEdge(BaseModel):
    source: str
    target: str


class EcosystemGraphResponse(BaseModel):
    nodes: list[EcosystemNode]
    edges: list[EcosystemEdge]
    # Reflects the `ecosystem.show_owners` server flag. False → owner data is
    # withheld and the frontend toggle is inert.
    show_owners: bool = False


# ── Documents ──────────────────────────────────────────────────────────────


class DocumentDetail(BaseModel):
    id: str
    owner_id: str | None = None
    owner_name: str | None = None
    # Whether the owner is still in the workspace (a member, or an org_admin
    # of its organization); false when they have left, or there is none. Only
    # the platform operator can change what a former member still owns.
    owner_in_workspace: bool
    read_visibility: str
    write_visibility: str
    name: str
    description: str
    instructions: str
    content: str
    attached_rooms_count: int = 0
    # Of `attached_rooms_count`, rooms the caller may not read, which are
    # never named to them. Counted only for whoever may manage the resource
    # (`gateway/resource_rooms.py`); for anyone else those rooms are left out.
    hidden_rooms_count: int = 0
    packages: list[str] = []
    scope: str = "global"  # "global" | "room"
    room_id: str | None = None
    created_by_agent_id: str | None = None
    created_by_agent_name: str | None = None
    created_at: str
    # As on `ReferenceDetail`, and `can_transfer`, which `can_manage` gives.
    # Those three are false for a room's own document, which is changed and
    # removed in its room, not through the library. A detail is always
    # returned whole, so its `can_read` is true.
    can_read: bool
    can_edit: bool
    can_manage: bool
    can_transfer: bool


# Whether the caller may remove a document from a room it is in: delete it if
# it is room-scoped (its creator, the room's owner, a tenant admin), unlink it
# if it is attached (those taking part in the room, a tenant admin).


class RoomDocumentDetail(DocumentDetail):
    """A document as seen from a room it is in: the room shares what is in
    it, whether the room's own or attached, with everyone who may read the
    room."""

    can_remove: bool


class DocumentSummary(BaseModel):
    id: str
    owner_id: str | None = None
    owner_name: str | None = None
    # Whether the owner is still in the workspace (a member, or an org_admin
    # of its organization); false when they have left, or there is none. Only
    # the platform operator can change what a former member still owns.
    owner_in_workspace: bool
    read_visibility: str
    write_visibility: str
    name: str
    description: str
    # Null when `can_read` is false: what is in it is withheld.
    instructions: str | None
    attached_rooms_count: int = 0
    # Of `attached_rooms_count`, rooms the caller may not read, which are
    # never named to them. Counted only for whoever may manage the resource
    # (`gateway/resource_rooms.py`); for anyone else those rooms are left out.
    hidden_rooms_count: int = 0
    packages: list[str] = []
    scope: str = "global"
    room_id: str | None = None
    created_by_agent_id: str | None = None
    created_by_agent_name: str | None = None
    created_at: str
    # As on `DocumentDetail`.
    can_read: bool
    can_edit: bool
    can_manage: bool
    can_transfer: bool


class RoomDocumentSummary(DocumentSummary):
    """A document as listed in a room it is in, whole, as on
    `RoomDocumentDetail`."""

    can_remove: bool


class DocumentCreateRequest(BaseModel):
    read_visibility: str = "private"
    write_visibility: str = "private"
    name: Name
    description: Description
    instructions: Instructions
    content: DocumentContent


class DocumentUpdateRequest(BaseModel):
    read_visibility: str | None = None
    write_visibility: str | None = None
    name: Name | None = None
    description: Description | None = None
    instructions: Instructions | None = None
    content: DocumentContent | None = None


class DocumentDeleteResponse(BaseModel):
    deleted_id: str
    detached_room_ids: list[str]
    affected_package_ids: list[str] = []


# ── Packages ───────────────────────────────────────────────────────────────


class PackageDetail(BaseModel):
    id: str
    owner_id: str
    owner_name: str | None = None
    # Whether the owner is still in the workspace (a member, or an org_admin
    # of its organization); false when they have left, or there is none. Only
    # the platform operator can change what a former member still owns.
    owner_in_workspace: bool
    read_visibility: str
    write_visibility: str
    name: str
    description: str
    instructions: str
    references_count: int = 0
    documents_count: int = 0
    attached_rooms_count: int = 0
    # Of `attached_rooms_count`, rooms the caller may not read, which are
    # never named to them. Counted only for whoever may manage the resource
    # (`gateway/resource_rooms.py`); for anyone else those rooms are left out.
    hidden_rooms_count: int = 0
    created_at: str
    # Whether the caller may open the package. Every route returns a package
    # whole, and only to whoever may open it: those who may read it, and
    # readers of a room it is attached to, which shares it.
    can_read: bool
    # As on `ReferenceDetail`.
    can_edit: bool
    can_manage: bool


class PackageCreateRequest(BaseModel):
    read_visibility: str = "private"
    write_visibility: str = "private"
    name: Name
    description: Description
    instructions: Instructions


class PackageUpdateRequest(BaseModel):
    read_visibility: str | None = None
    write_visibility: str | None = None
    name: Name | None = None
    description: Description | None = None
    instructions: Instructions | None = None


class PackageDeleteResponse(BaseModel):
    deleted_id: str
    detached_room_ids: list[str]


class PackageMemberRemoveResponse(BaseModel):
    package_id: str
    member_id: str
    # The rooms that lost sight of the member, of those the caller may read.
    affected_room_ids: list[str]
    affected_room_names: list[str]
    # How many more lost sight of it among rooms the caller may not read,
    # which are never named to them.
    hidden_affected_rooms_count: int


# ── Templates ─────────────────────────────────────────────────────────────────


class TemplateSummary(BaseModel):
    """A template as it appears in the catalogue.

    Deliberately without `content`: a listing is a browse, and shipping every
    stored document to render a list of names would grow with the registry.
    Fetch one to get its content.
    """

    id: str
    # None for an official template, which comes with Switch.
    owner_id: str | None
    owner_name: str | None = None
    # Whether the owner is still in the workspace (a member, or an org_admin
    # of its organization); false when they have left, or there is none. Only
    # the platform operator can change what a former member still owns.
    owner_in_workspace: bool
    name: str
    description: str
    kind: str
    # What it is for (see `template_use_cases`); None when nobody said.
    use_case: UseCase | None
    # How many agents and rooms the document describes, conditional ones
    # included; None for a document that does not parse.
    agent_count: int | None
    room_count: int | None
    read_visibility: str
    write_visibility: str
    # Comes with Switch: served by the server on every workspace, and changed
    # by nobody (see `official_templates`).
    official: bool = False
    # What the caller may do with it, so a client shows Edit and Remove only
    # where the server would say yes. Admin here means the tenant's, which a
    # client cannot tell from the user's global role.
    can_edit: bool
    can_manage: bool
    # Why a person should not run it by hand, for a client to give beside a
    # greyed Run; None when nothing stands in the way. Advice, not a refusal.
    run_blocked_reason: str | None
    # How many times it has been run in this workspace, by people and agents,
    # since runs were first counted, and when last; None if never.
    run_count: int
    last_run_at: datetime | None
    version: int
    size_bytes: int
    created_at: str
    updated_at: str


class TemplateDetail(TemplateSummary):
    content: str


class TemplateRunRecorded(BaseModel):
    template_id: str
    run_count: int
    # False when a run of it was already counted for the caller a moment ago
    # (`REPORTED_RUN_WINDOW`), so this report was not.
    counted: bool


# The document has its own budget (TEMPLATE_MAX_BYTES); these are the labels
# around it. Bounded because the columns are unbounded `Text` and nothing else
# in the request path caps a field — without these, a name is as big as the
# body someone is willing to send.
TEMPLATE_NAME_MAX = 200
TEMPLATE_DESCRIPTION_MAX = 2000
TEMPLATE_KIND_MAX = 64


def _known_use_case(value: object) -> object:
    """Refuse a use case outside the list, naming the list: the type alone
    would answer with a message that does not say which field it means."""
    if value is not None and not is_use_case(value):
        raise PydanticCustomError(
            "unknown_use_case",
            "'{value}' is not a use case. Use one of: {known}, or null for none.",
            {"value": value, "known": ", ".join(USE_CASES)},
        )
    return value


TemplateUseCase = Annotated[UseCase | None, BeforeValidator(_known_use_case)]


class TemplateCreateRequest(BaseModel):
    # Same stance as the update request: a body naming a field this does not
    # have is a caller expecting something, and ignoring it silently answers
    # 201 to a request that did not do what was asked.
    model_config = {"extra": "forbid"}

    name: str = Field(min_length=1, max_length=TEMPLATE_NAME_MAX)
    description: str = Field(default="", max_length=TEMPLATE_DESCRIPTION_MAX)
    kind: str = Field(default="room", min_length=1, max_length=TEMPLATE_KIND_MAX)
    use_case: TemplateUseCase = None
    # Shared with the workspace and changed by the owner or an admin, unless said otherwise.
    read_visibility: str = "public"
    write_visibility: str = "private"
    content: str = Field(min_length=1)


class TemplateUpdateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    name: str | None = Field(default=None, min_length=1, max_length=TEMPLATE_NAME_MAX)
    description: str | None = Field(default=None, max_length=TEMPLATE_DESCRIPTION_MAX)
    kind: str | None = Field(default=None, min_length=1, max_length=TEMPLATE_KIND_MAX)
    content: str | None = Field(default=None, min_length=1)
    # Sent as null to clear it; left out to leave it as it is.
    use_case: TemplateUseCase = None
    read_visibility: str | None = None
    write_visibility: str | None = None


class TemplateDeleteResponse(BaseModel):
    deleted_id: str


class TemplateValidateRequest(BaseModel):
    model_config = {"extra": "forbid"}

    content: str


class TemplateFinding(BaseModel):
    code: str
    message: str
    subject: str | None = None
    # Whether this one is a refusal rather than a remark.
    blocking: bool = False


class TemplateValidateResponse(BaseModel):
    """What the checker made of a document, and whether it bars the door.

    `blocked` is the only part an upload consults: a document that is not YAML
    at all is refused, everything else is said and then allowed. `ok` is the
    wider question of whether anything is wrong, which a form shows without
    acting on.
    """

    ok: bool
    blocked: bool
    errors: list[TemplateFinding]
    warnings: list[TemplateFinding]


#: The metrics a server with no box cluster offers: hosted agents' own aren't
#: among them, so their budgets are refused there exactly as before boxes.
_V1Metric = StrEnum(  # type: ignore[misc]
    "UsageMetric",
    {
        m.name: m.value
        for m in UsageMetric
        if m not in (UsageMetric.AWAKE_MINUTES, UsageMetric.HOSTED_AI_CALLS)
    },
)


class BudgetCreateRequest(BaseModel):
    """A new budget. `agent_id` null covers every agent in the workspace;
    `model` empty covers every model."""

    agent_id: str | None
    metric: UsageMetric
    model: str
    amount_limit: int = Field(gt=0, le=MAX_BUDGET_AMOUNT)
    period_hours: int = Field(gt=0, le=MAX_BUDGET_PERIOD_HOURS)

    @field_validator("metric", mode="before")
    @classmethod
    def _no_hosted_metrics_without_a_box_cluster(cls, value: Any) -> Any:
        """Without a box cluster, hosted agents' metrics don't exist. Refused as
        a field error, so the 422 lists the same errors, in the same order and
        before the handler runs, as before boxes."""
        if box_cluster_on():
            return value
        try:
            TypeAdapter(_V1Metric).validate_python(value)
        except ValidationError as error:
            first = error.errors()[0]
            raise PydanticCustomError(
                first["type"], first["msg"], first.get("ctx")
            ) from None
        return value

    @model_validator(mode="after")
    def _model_only_on_token_metrics(self) -> BudgetCreateRequest:
        if self.metric not in BUDGET_METRICS:
            raise ValueError(f"A {self.metric.value} budget can't be set here")
        if self.model and self.metric not in PER_MODEL_METRICS:
            raise ValueError(
                f"A {self.metric.value} budget cannot name a model: "
                f"{self.metric.value} are not counted per model"
            )
        return self


class BudgetUpdateRequest(BaseModel):
    amount_limit: int = Field(gt=0, le=MAX_BUDGET_AMOUNT)
    period_hours: int = Field(gt=0, le=MAX_BUDGET_PERIOD_HOURS)


class BudgetResponse(BaseModel):
    """A budget and what has been spent against it in the current period,
    which ends at `resets_at`."""

    id: str
    agent_id: str | None
    agent_name: str | None
    metric: str
    model: str
    amount_limit: int
    period_hours: int
    spent: int
    resets_at: datetime
    exhausted: bool


# ── Switch Trust ──────────────────────────────────────────────────────────────


DecisionChoice = Literal["server_default", "endpoint"]


class DecisionServerDefault(BaseModel):
    """The server's decision service as it describes its default in
    `/health`: the label people see and the model. Both null when it does not
    say, there is none, or it could not be read."""

    label: str | None
    model: str | None


class DecisionSettingsResponse(BaseModel):
    """What a workspace's rooms use: the server's decision service, or (on a
    self-hosted server, `endpoint_allowed`) the workspace's own `endpoint`.
    The key is never returned, only whether one is stored. The model is the
    operator's choice; `server_default` names it.

    `available` is whether auto-route can act in the workspace now (the
    server's flag and a decision service to ask), and `reason` why not."""

    backend: DecisionChoice
    endpoint: str | None
    has_key: bool
    threshold: float | None
    endpoint_allowed: bool
    server_default: DecisionServerDefault
    available: bool
    reason: str | None


class DecisionSettingsUpdateRequest(BaseModel):
    """`backend` is `server_default` or `endpoint`; anything else is refused
    by the route with `backend_not_offered`, since the model is the server's
    choice. `api_key` omitted keeps the stored key while the endpoint's URL
    stays the same; moving a keyed endpoint to another URL needs a new key or
    `clear_api_key`, which drops it. A key is the endpoint's bearer token."""

    backend: str = Field(max_length=64)
    endpoint: str | None = None
    api_key: str | None = None
    clear_api_key: bool = False
    threshold: float | None = Field(default=None, ge=0, le=1)

    @model_validator(mode="after")
    def _validate(self) -> DecisionSettingsUpdateRequest:
        if self.api_key is not None and not self.api_key.strip():
            raise ValueError(
                "api_key must not be blank; omit it to keep the stored key, or "
                "set clear_api_key"
            )
        if self.backend == "endpoint":
            value = self.endpoint
            if value is None or not value.strip():
                raise ValueError("a self-hosted endpoint needs its URL")
            if value != value.strip():
                raise ValueError("endpoint has leading or trailing whitespace")
            parts = urlsplit(value)
            if parts.scheme not in ("http", "https"):
                raise ValueError("endpoint must be an http(s) URL")
            if not parts.netloc:
                raise ValueError("endpoint must include a host")
        return self


class DecisionSettingsTestRequest(DecisionSettingsUpdateRequest):
    """The PUT body with `backend: "endpoint"`, or `backend: "default"` (or
    `server_default`) to test the server's decision service with the server's
    own endpoint and key, never the workspace's."""


TestErrorCode = Literal[
    "unreachable",
    "timeout",
    "unauthorized",
    "bad_answer",
    "backend_unavailable",
    "not_configured",
    "refused",
]


class DecisionTestError(BaseModel):
    code: TestErrorCode
    message: str


class DecisionTestResponse(BaseModel):
    """The sample decision's pick (`agent`, None for nobody), confidence and
    latency, or why there was none."""

    ok: bool
    agent: str | None
    model_choice: str | None
    confidence: float | None
    latency_ms: int | None
    backend: str | None
    error: DecisionTestError | None


class OrganizationGuardrailsResponse(BaseModel):
    """The Switch Trust policy the organization connected, as its admins see
    it: never the API key, only its last four characters, None when it can't
    be read. `policy_name` is Switch Trust's name for the policy when it gave
    one; `policy_url` where Switch Trust shows it, when Switch knows.
    `share_agent_instructions` is whether the agent inventory sent to Switch
    Trust carries managed agents' instructions; false when not connected."""

    connected: bool
    policy_id: str | None
    policy_name: str | None
    policy_url: str | None
    api_key_last4: str | None
    connected_by_name: str | None
    connected_at: str | None
    share_agent_instructions: bool


class WorkspaceGuardrails(BaseModel):
    """The Switch Trust policy that checks the bound workspace's messages, as
    anyone in it may read it: which policy, never the key it is checked with.
    `policy_id` is null when nothing checks them; `policy_name` is Switch
    Trust's name for it, when it gave one; `policy_url`, where the policy is
    shown on Switch Trust, is null too when it is on an endpoint Switch
    cannot link into."""

    checking: bool
    policy_id: str | None
    policy_name: str | None
    policy_url: str | None


class OrganizationGuardrailsConnectRequest(BaseModel):
    """A policy and its API key, both from Switch Trust. Switch Trust's
    address is not asked for: it is Switch's own."""

    policy_id: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ]
    api_key: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ]


class OrganizationGuardrailsUpdateRequest(BaseModel):
    """What can change about a connected policy without connecting it again:
    whether the agent inventory carries managed agents' instructions."""

    share_agent_instructions: bool


# ── Feature flags ────────────────────────────────────────────────────────────


class FeatureFlagState(BaseModel):
    key: str
    enabled: bool


class FeatureFlagsResponse(BaseModel):
    flags: list[FeatureFlagState]


class SlackOwnAppSetup(BaseModel):
    """What it takes to create a Slack app of your own for this server."""

    manifest: dict[str, Any]
    #: Slack's create-app page, already filled in with `manifest`.
    create_url: str


class SlackTokensCheck(BaseModel):
    bot_token: str
    app_token: str


class SlackTokensChecked(BaseModel):
    workspace_id: str
    workspace_name: str
    bot_name: str


class SignalDaemonCheck(BaseModel):
    daemon_url: str
    daemon_secret: str | None


class SignalAccountSummary(BaseModel):
    #: None for an account made without a phone number.
    number: str | None
    aci: str


class SignalDaemonChecked(BaseModel):
    version: str
    accounts: list[SignalAccountSummary]


class ZulipServerCheck(BaseModel):
    server_url: str


class ZulipServerChecked(BaseModel):
    # The organization's own address, from its server settings: what the
    # connection is saved with, whatever address was typed.
    realm_url: str
    realm_name: str
    zulip_version: str
    feature_level: int
    # Whether Switch can run on this version of Zulip.
    supported: bool


class ZulipBotCheck(BaseModel):
    server_url: str
    bot_email: str
    api_key: SecretStr
    # The account that makes one bot per agent, where the person gives one;
    # both or neither.
    owner_email: str | None = None
    owner_api_key: SecretStr | None = None


class ZulipBotChecked(ZulipServerChecked):
    bot_full_name: str
    bot_email: str
    owner_name: str | None
    # The agent bots owner, as Zulip names them; None where none was given.
    agent_bots_owner_name: str | None
    # How a turn shows: by editing Switch's message ("live"), where the
    # organization lets messages be edited any time, else by reactions.
    turn_mode: Literal["live", "reactions"]


class ZulipAccountCheckRequest(BaseModel):
    server_url: str
    email: str
    api_key: SecretStr


class ZulipAccountChecked(ZulipServerChecked):
    # The account as Zulip names it: whoever Switch makes the bot with.
    full_name: str
    turn_mode: Literal["live", "reactions"]


# ── Data retention ──────────────────────────────────────────────────────────


class RetentionPolicyRequest(BaseModel):
    message_retention_days: int = Field(ge=1, le=MAX_MESSAGE_RETENTION_DAYS)


class RetentionPolicyResponse(BaseModel):
    """The workspace's retention policy. `message_retention_days` null means
    messages are kept forever."""

    message_retention_days: int | None
    updated_at: datetime | None
    updated_by_user_id: str | None


class RetentionPreviewResponse(BaseModel):
    """What a window would delete if it applied now."""

    message_retention_days: int
    messages_to_delete: int


class PrivateChannelRoom(BaseModel):
    """A Public room on a private channel, as the clean-up's preview lists it
    (`private_channel_rooms.Candidate`)."""

    room_id: str
    name: str
    bridge_id: str
    bridge_name: str | None
    bridge_type: str | None
    # The recorded type; None when none was recorded.
    channel_type: str | None
    people: int
    # Whether the platform can list the channel's members; None when its
    # messaging app is not running.
    members_listed: bool | None
    # Why the room starts unticked: "members_not_listed",
    # "channel_type_not_recorded", "channel_type_unknown", "many_people" or
    # "bridge_not_connected". Empty when none.
    cautions: list[str]
    recommended: bool


class PrivateChannelRoomsPreview(BaseModel):
    rooms: list[PrivateChannelRoom]


class MakeRoomsPrivateRequest(BaseModel):
    """The rooms from the preview the admin confirmed."""

    room_ids: list[str] = Field(min_length=1, max_length=200)


class PrivateChannelRoomsCount(BaseModel):
    count: int


class AskPlatformRequest(BaseModel):
    """Which listed rooms of unrecorded type to ask about; all of them, a
    batch at a time, when absent."""

    room_ids: list[str] | None = Field(default=None, max_length=200)


class AnsweredRoom(BaseModel):
    room_id: str
    channel_type: str


class UnansweredRoom(BaseModel):
    room_id: str
    # "bridge_not_connected" or "could_not_tell".
    reason: str


class AskPlatformResponse(BaseModel):
    answered: list[AnsweredRoom]
    unanswered: list[UnansweredRoom]
    # "rate_limited" or "timed_out" when the batch stopped early.
    stopped: str | None
    # Listed rooms still to ask about: no recorded type, and not already
    # found unplaceable.
    remaining: int


class SkippedRoom(BaseModel):
    room_id: str
    # "not_found", "already_private", "archived" or "not_eligible".
    reason: str


class MakeRoomsPrivateResponse(BaseModel):
    changed: list[str]
    skipped: list[SkippedRoom]


# ── Erasing a person ────────────────────────────────────────────────────────


class ClaimantDetail(BaseModel):
    user_id: str
    name: str


class PersonDetail(BaseModel):
    """Someone seen in the workspace's rooms.

    `kind` is `identity` for a person on a connected chat app, where `id` is
    their platform identity; `former` for a person on an app since
    disconnected, where `id` is the transport id their messages carry and
    `bridge_name` is null; or `member` for a person taking part from Switch
    Console, where `id` is their member client, `platform` is `switch` and
    `bridge_name` is null (a deleted account's shows as "Former member").
    Erase by passing `id` in the matching list of the request.
    """

    id: str
    kind: Literal["identity", "former", "member"]
    username: str
    platform: str
    bridge_name: str | None
    message_count: int
    claimed_by: list[ClaimantDetail]


class ErasureCreateRequest(BaseModel):
    external_user_ids: list[str] = Field(default_factory=list, max_length=50)
    former_sender_ids: list[str] = Field(default_factory=list, max_length=50)
    member_client_ids: list[str] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def _names_someone(self) -> ErasureCreateRequest:
        if (
            not self.external_user_ids
            and not self.former_sender_ids
            and not self.member_client_ids
        ):
            raise ValueError("name at least one person to erase")
        return self


class ErasureDetail(BaseModel):
    id: str
    state: Literal["queued", "running", "done", "failed"]
    identities: int
    identities_erased: int
    messages_deleted: int
    files_deleted: int
    error: str | None
    requested_by_user_id: str | None
    created_at: datetime
    completed_at: datetime | None


class RoomFreezeResult(BaseModel):
    # The room as the caller may see it; null when it is one they may not
    # see, which administering the workspace does not change.
    room: RoomDetail | None
    # Why the room could not be told it was frozen or unfrozen, or null when
    # it was. The change holds either way.
    notice_error: str | None


# ── Suspension and key rotation ──────────────────────────────────────────────


class SuspendRequest(BaseModel):
    """Why the agent or person is suspended, kept on it and in the audit log."""

    reason: str = Field(min_length=1, max_length=2000)


class AgentSuspensionResponse(BaseModel):
    agent_id: str
    # Null once the agent is no longer suspended.
    suspension: AgentSuspension | None


class PersonSuspensionResponse(BaseModel):
    user_id: str
    suspended: bool
    suspended_at: datetime | None
    reason: str | None
    by_role: str | None
    # The agents suspended, or let back in, with the person, by workspace.
    agents: dict[str, list[str]]


class RotateAgentKeyResponse(BaseModel):
    """The agent's new key, shown this once as when the agent was registered.
    Every connection made with the old key has been closed."""

    agent_id: str
    api_key: str

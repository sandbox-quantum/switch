from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, model_validator

from switch_core.session_activity.visibility import AgentActivity

# The most subagents one bulk registration may name: each is registered on its
# own, with a call to every messaging app of its workspace.
SUBAGENTS_MAX = 50

# ── Agent integration profile ─────────────────────────────────────────────────


# How an agent-type supports a session-control command (reset / compact /
# interrupt):
#   - "unsupported": the command never applies to this agent-type.
#   - "always": the agent-type can always act on it, regardless of session.
#   - "session_dependent": support depends on the specific live session — e.g.
#     a Claude Code session launched from Switch Console can be controlled, but a
#     standalone `claude` session started in a plain terminal cannot. The live
#     session declares its own capabilities via AgentRuntimeState.
CommandLevel = Literal["unsupported", "always", "session_dependent"]


class CommandCapabilities(BaseModel):
    reset: CommandLevel = "unsupported"
    compact: CommandLevel = "unsupported"
    interrupt: CommandLevel = "unsupported"


class IntegrationProfile(BaseModel):
    # Profiles stored by older servers carry a retired `task_protocol` key;
    # unknown keys are dropped so those profiles still load.
    model_config = ConfigDict(extra="ignore")

    connection_model: Literal[
        "always_on", "session_addressable", "session_passive", "auto_session"
    ]
    message_exchange: bool
    pre_invocation_mediation: list[str]
    post_invocation_mediation: list[str]
    event_reporting: list[str]
    # Defaults to all-"unsupported" so integration profiles persisted before
    # this feature (which lack the key) re-validate cleanly and behave as
    # "no session-control support" until the agent is re-registered.
    command_capabilities: CommandCapabilities = CommandCapabilities()


class ToolSpec(BaseModel):
    name: str
    description: str
    parameters: dict[str, Any] | None = None


class ModelSpec(BaseModel):
    name: str
    description: str


class RegistrationResult(BaseModel):
    agent_id: str
    api_key: str
    oauth_client_id: str | None = None


# ── Reporting ─────────────────────────────────────────────────────────────────


class ToolCallReport(BaseModel):
    type: Literal["tool_call"] = "tool_call"
    tool_name: str
    arguments: dict[str, Any]
    result: Any
    request_id: str
    timestamp: str
    duration_ms: int | None = None
    cost: float | None = None


class ReportRefused(Exception):
    """A report of tool and model calls Switch will not store, with why in
    words for the agent that sent it."""


class LlmCallReport(BaseModel):
    type: Literal["llm_call"] = "llm_call"
    model: str
    messages: list[dict[str, Any]]
    response: Any
    request_id: str
    timestamp: str
    usage: dict[str, Any] | None = None
    duration_ms: int | None = None
    cost: float | None = None


class RoomDescriptor(BaseModel):
    id: str
    name: str
    description: str
    transport_room_id: str
    # Deprecated alias of `transport_room_id`, sent for the compatibility
    # window. Connectors are installed copies and only update when someone
    # clicks Update, so both names are carried until the shipped ones have
    # moved. Same value in both; nothing dereferences either.
    matrix_room_id: str
    archived: bool = False
    # Frozen by a workspace admin: read-only until they unfreeze it.
    frozen: bool = False
    # The room's collaboration bridge, or None for an internal-only room.
    # Carried so a caller that already resolved the room does not have to read
    # it again to decide whether an outbound signal has anywhere to go.
    bridge_id: str | None = None
    # The client app the room is for (`chats.ROOM_KIND_KEY`), or None.
    room_kind: str | None = None


# Whether an agent is up at all, outside any one room: `not_tracked` for an
# agent that only polls, which holds nothing Switch can see between polls.
OverallStatus = Literal["online", "offline", "not_tracked"]


class AgentStatus(StrEnum):
    LIVE = "live"
    DISCONNECTED = "disconnected"
    AWAITING_MANUAL_POLL = "awaiting_manual_poll"
    NO_SESSION = "no_session"
    # auto_session agent with no live session for the room but a connector
    # actively watching (global "watching" heartbeat) — it will spin up a
    # session on demand when addressed.
    DORMANT = "dormant"
    # Reachable, but its addressing policy does not admit this sender, so it
    # will decline in the room rather than act. Not a connectivity state: the
    # message is still delivered and still answered, just with a refusal.
    NOT_PERMITTED = "not_permitted"


class RoomWideMentionStatus(StrEnum):
    """What a room-wide mention did, reported under `everyone`.

    What Switch sent, not what the platform confirmed: the bridge posts after
    `send_targeted_message` has returned.
    """

    # The bridge posts it as the platform's channel-wide mention, or the
    # platform already notifies every member of every message (Telegram).
    SENT = "sent"
    # The platform has no channel-wide mention a bot can send (Teams). The
    # message still posts; nobody is paged by it.
    UNSUPPORTED = "unsupported"
    # The room has no chat platform, so there is nobody to page.
    NO_BRIDGE = "no_bridge"
    # The room's bridge is not running, or has no channel for the room, so the
    # message reaches the room but not its chat platform.
    BRIDGE_UNAVAILABLE = "bridge_unavailable"


class TrustFeedback(BaseModel):
    """What Switch Trust did to a message an agent sent, for the agent that
    sent it. Only made when it did something: a message it let through
    untouched carries none.

    `outcome` is `redacted` when Switch Trust redacted the message, with what
    the room received in `delivered` (which can match what was sent when
    there was nothing it could cut); otherwise `alerted` (flagged and
    delivered as sent) or `errored` (delivered as sent, not fully checked).
    A redacted message can also have been flagged or not fully checked, say a
    caption redacted beside a file that was flagged: `alert` then says which,
    so the redaction does not hide it. `note` is what the room was warned:
    the notice posted under the message, and for files the notes their first
    file's caption carries. When a notice was due but could not be posted,
    `note` is unset and `notice_error` says why, so the agent is not told the
    room was warned when it was not. `card` is
    `dropped` when Switch Trust redacted the message's card, which was then
    not sent: only `delivered` reached the room."""

    outcome: Literal["redacted", "alerted", "errored"]
    delivered: str | None
    alert: Literal["alerted", "errored"] | None = None
    note: str | None
    notice_error: str | None
    card: Literal["dropped"] | None = None

    def to_result(self) -> dict[str, str]:
        """The tool-result form: the fields that are set, and no others."""
        return self.model_dump(exclude_none=True)


class SentMessage(BaseModel):
    event_id: str
    trust: TrustFeedback | None
    # The names a card's `pressers` gave that matched nobody in the room.
    pressers_unmatched: list[str] = []


class SendTargetedResult(BaseModel):
    event_id: str
    target_statuses: dict[str, AgentStatus | RoomWideMentionStatus]
    trust: TrustFeedback | None
    pressers_unmatched: list[str] = []


class ParticipantDescriptor(BaseModel):
    id: str
    name: str
    type: Literal["agent", "user"]
    agent_type: str | None = None
    display_name: str | None = None
    status: AgentStatus | None = None
    # The room-scoped role this agent currently (live-lease) holds, if any.
    room_role: str | None = None
    # The agent's room-scoped alias, if any: `@<alias>` addresses it in this
    # room exactly like its real name.
    alias: str | None = None


class RoomDetailDescriptor(BaseModel):
    id: str
    name: str
    description: str
    channel_type: str | None
    admin_mode: bool
    instructions: str | None
    transport_room_id: str
    # Deprecated alias of `transport_room_id`, sent for the compatibility
    # window. Connectors are installed copies and only update when someone
    # clicks Update, so both names are carried until the shipped ones have
    # moved. Same value in both; nothing dereferences either.
    matrix_room_id: str
    created_at: str
    bridge_id: str | None
    bridge_display_name: str | None
    external_channel_id: str | None
    # An https link that opens the room's channel on its app, or None (no
    # channel, the bridge is down, or the app gives no web link).
    channel_url: str | None
    # The client app the room is for (`chats.ROOM_KIND_KEY`); None for an
    # ordinary room.
    room_kind: str | None
    # The group this room belongs to (navigation layer), or null if standalone.
    # `group_path` is the human-readable ancestry, e.g. "Parent / Child".
    group_id: str | None
    group_name: str | None
    group_path: str | None
    agent_names: list[str]
    agent_statuses: dict[str, str]
    connected_user_names: list[str]
    # Names of agents configured to receive `room_join` and `room_leave`
    # events in this room.
    join_event_listeners: list[str] = []
    # Per-room agent aliases, keyed by agent name → alias (only agents that
    # have an alias in this room appear).
    aliases: dict[str, str] = {}
    # What each agent runs with in this room in place of its own settings
    # (`model`, `advanced_config`, `instructions`, each only when set), keyed
    # by agent name; an agent that runs here as it does everywhere is absent.
    agent_room_settings: dict[str, dict[str, Any]] = {}
    # The room's assumable roles, mirroring `list_roles`: each entry carries
    # `name`, `exclusive`, `instructions_preview`, `held_by` (holder objects
    # with presence), and `assumable_by_me`.
    roles: list[dict[str, Any]] = []
    archived: bool = False
    # What people who don't manage the room see of its agents' work: "all"
    # or "status" (`session_activity.visibility`).
    agent_activity: AgentActivity
    # Whether the room's agents post a greeting as they join
    # (`AGENT_GREETINGS_KEY`).
    agent_greetings: bool
    # The items plugins keep in the room (`plugins/`), and for each plugin and
    # type among them its instructions and accesses, as `list_room_items`.
    items: list[dict[str, Any]]
    item_types: list[dict[str, Any]]


EventType = Literal[
    "message",
    "command",
    "room_join",
    "room_leave",
]


class AttachmentRef(BaseModel):
    """A pointer to a media attachment on a message event.

    Carries metadata plus the media URI (the `mxc` field, an opaque key) only,
    never the bytes. The
    actual file is fetched on demand via the media-download endpoint.
    """

    filename: str
    mimetype: str
    size: int
    mxc: str
    msgtype: str


FollowUp = Literal["thread_follow_up", "channel_follow_up", "main_agent", "one_to_one"]


class MessagePayload(BaseModel):
    addressed: bool
    sender: str
    sender_name: str
    # Who sent this: "user" (a human on a bridge), "agent", or "platform"
    # (the Switch app itself). None on rows written before the field existed.
    sender_kind: str | None = None
    # For a platform message: the display name of the person whose authority
    # it carries (a template's creator behind its kickoff), else None.
    on_behalf_of: str | None = None
    message_id: str
    body: str
    timestamp: int
    thread_id: str | None = None
    attachments: list[AttachmentRef] = []
    # The words this chat opened with, posted in the agent's name as it
    # joined (a Switch Console chat's welcome), so the agent can be told what
    # it said; None everywhere else.
    opening_message: str | None = None
    # The sending person's role in the room's workspace when the message
    # arrived: "admin" or "member". None for an agent, the platform,
    # or a person no Switch user has claimed.
    sender_role: str | None = None
    # The messaging app the room is on, by its name for a reader ("Zulip"),
    # so the agent can tell without looking the room up. None for a room on
    # none, and on history replayed as context.
    platform: str | None = None
    # The receiving agent's setting for messages sent while it works: "steer"
    # into the running turn, or "queue" behind it.
    mid_turn_delivery: Literal["steer", "queue"] = "steer"
    # What Switch has to tell the agent before this message, such as that
    # its template has a new revision it was not brought fully up to; told
    # with every message until the agent reads about it. None for nothing.
    switch_notice: str | None = None
    # True when the message tagged nobody and Switch routed it to this agent
    # (`delivery/decision.py`). Such a message is always addressed, so every
    # host wakes for it. `routed_reason` says why: "decided", the decision
    # service picked this agent; "fallback", the decision service was
    # unavailable and this agent is the room's triage agent. None when not
    # routed.
    routed: bool = False
    routed_reason: Literal["decided", "fallback"] | None = None
    # Which follow-the-conversation rule delivered a message that tagged
    # nobody (`delivery/conversation.py`): "thread_follow_up", a reply in a
    # thread the agent spoke or was tagged in last; "channel_follow_up", the
    # sender's next channel message in an exchange with the agent;
    # "main_agent", the room's routing mode is One agent naming it;
    # "one_to_one", the agent is the only one in an Auto-route or Follow-ups
    # room whose only person sent it.
    # The agent may stay
    # silent on such a message. None when the message named the agent, or was
    # routed (`routed_reason`).
    follow_up: FollowUp | None = None
    # True for a message nobody asked this agent, passed to it as it arrived
    # because the agent was working in the room, a room whose people read its
    # threads as one conversation (Zulip): context for the work in hand,
    # never a request, and never a reason to start work. `addressed` is False.
    context: bool = False


class CommandPayload(BaseModel):
    command: str
    args: str = ""
    user_id: str
    user_name: str
    # Thread root of the originating command message, so a controller executing
    # the command (e.g. Switch Console on reset/compact) can have the agent post its
    # completion notice back into that same thread. None when the command was
    # not in a thread.
    thread_id: str | None = None


class RoomJoinPayload(BaseModel):
    # The joiner's participant id (the member event's state_key) and display
    # name. room_id / bridge_id / channel_type live on the enclosing AgentEvent.
    member: str
    member_name: str
    timestamp: int
    # Whether the receiving agent is configured to react to join events in this
    # room (per-room, per-agent). The event is delivered regardless; connectors
    # use this to decide whether to surface it.
    listening: bool


class RoomLeavePayload(BaseModel):
    # The member who left (their participant id) and display name, as on
    # `RoomJoinPayload`. room_id / bridge_id / channel_type live on the
    # enclosing AgentEvent.
    member: str
    member_name: str
    timestamp: int
    # Whether the receiving agent is set to hear about members coming and
    # going in this room: the same per-room, per-agent setting as join events.
    listening: bool
    # Who took them out, when someone did; None when they left on their own
    # (or their platform did not say).
    removed_by: str | None = None


Payload = MessagePayload | CommandPayload | RoomJoinPayload | RoomLeavePayload

_PAYLOAD_TYPE: dict[str, type[BaseModel]] = {
    "message": MessagePayload,
    "command": CommandPayload,
    "room_join": RoomJoinPayload,
    "room_leave": RoomLeavePayload,
}


class AgentEvent(BaseModel):
    type: EventType
    room_id: str
    bridge_id: str | None = None
    channel_type: str | None = None
    payload: Payload

    @model_validator(mode="before")
    @classmethod
    def _parse_payload(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("payload"), dict):
            payload_cls = _PAYLOAD_TYPE.get(data.get("type", ""))
            if payload_cls:
                data["payload"] = payload_cls.model_validate(data["payload"])
        return data

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import ColumnElement, select

from switch_core import room_admins, room_policy
from switch_core.addressing import (
    AddressingPolicy,
    can_address,
    default_agent_policy,
    parse_policy,
)
from switch_core.agent_display_name import (
    agent_label_with_identifier,
    normalise_display_name,
)
from switch_core.agent_icon import (
    drop_third_party_avatar,
    generated_icon_url,
    normalise_icon_url,
    prepare_icon_url,
    refuse_third_party_avatar,
)
from switch_core.agent_replies import agent_replied
from switch_core.aliases import check_alias_collisions, validate_alias_format
from switch_core.approver_mention import approver_in
from switch_core.authz import (
    Principal,
    require_group_filing,
    require_manage,
)
from switch_core.bridges.agent.api.session_reporter import SessionReporter
from switch_core.bridges.agent.api_key_cache import ApiKeyCache
from switch_core.bridges.agent.protocol.agent_connections import (
    AgentConnectionRegistry,
    ClientDeclaration,
)
from switch_core.bridges.agent.protocol.agent_detail import (
    AgentProfileUpdate,
    agent_facing_summary,
    assemble_agent_detail,
    describe_addressing,
    list_agent_summaries,
    shown_to,
)
from switch_core.bridges.agent.protocol.event_buffer import EventBuffer
from switch_core.bridges.agent.protocol.presence import rooms_occupied
from switch_core.bridges.agent.protocol.statuses import compute_agent_statuses
from switch_core.bridges.agent.protocol.timeline import (
    coalesce_attachment_groups,
    thread_of,
    timeline_entry,
)
from switch_core.bridges.agent.protocol.types import (
    AgentEvent,
    AgentStatus,
    IntegrationProfile,
    LlmCallReport,
    ModelSpec,
    ParticipantDescriptor,
    RegistrationResult,
    ReportRefused,
    RoomDescriptor,
    RoomDetailDescriptor,
    RoomWideMentionStatus,
    SendTargetedResult,
    SentMessage,
    ToolCallReport,
    ToolSpec,
    TrustFeedback,
)
from switch_core.bridges.agent.registration_bootstrap import acting_owner_id
from switch_core.bridges.agent.room_access_cache import RoomAccessCache
from switch_core.bridges.agent.turn_asker import acts_with_owner_rights, turn_thread
from switch_core.bridges.collaboration.adapter import (
    AgentIdentity,
    AgentIdentityConflict,
    agent_identity,
)
from switch_core.bridges.collaboration.models import BridgeOperationError
from switch_core.bridges.resource.service import ResourceService
from switch_core.budgets import BudgetGuard
from switch_core.channel_links import channel_web_url
from switch_core.chats import is_console_chat, people_are_members, room_kind_of
from switch_core.chats.service import ChatError
from switch_core.clients.actor import AgentActor, SystemActor
from switch_core.clients.admin_messages import (
    SAID_FOR_AGENT_FLAG,
    AdminMessageType,
)
from switch_core.clients.agent_admin import AgentRequests
from switch_core.db.audit import AuditAction, record_audit_event, request_actor
from switch_core.db.models import (
    Agent,
    AgentRuntimeState,
    ApiKey,
    Client,
    CollaborationBridge,
    Model,
    Reference,
    RoleLease,
    Room,
    RoomGroup,
    RoomRole,
    RoomSchedule,
    Template,
    Tool,
    User,
    require_tenant_id,
    room_agents,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_runtime_state_store import (
    IDLE as RUNTIME_STATE_IDLE,
)
from switch_core.db.stores.agent_runtime_state_store import (
    AgentRuntimeStateStore,
)
from switch_core.db.stores.budget_store import BudgetStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.plugin_store import RoomItemStore
from switch_core.db.stores.room_group_store import RoomGroupStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_schedule_store import RoomScheduleStore
from switch_core.db.stores.room_store import visible_to_agent
from switch_core.db.stores.user_store import UserStore
from switch_core.db.tenant_lookup import tenants_with_active_runtime_states
from switch_core.deeplinks import deeplink_for_platform
from switch_core.delivery.addressing import MENTIONS_KEY
from switch_core.events import (
    LlmCallReport as RoomLlmCallReport,
)
from switch_core.events import (
    ToolCallReport as RoomToolCallReport,
)
from switch_core.feature_flags import skills_enabled
from switch_core.platform_access import administers_on_record
from switch_core.plugins.item_tools import (
    delete_kept_item_file,
    list_kept_item_files,
    read_kept_item_file,
    write_kept_item_files,
)
from switch_core.plugins.items import agent_item, agent_item_types, issue_pass
from switch_core.plugins.relay import kept_store_url, relay_url
from switch_core.plugins.service import kind_refusal
from switch_core.quotas import UNLIMITED, CreationQuotas, require_agent_room
from switch_core.room_invites import (
    require_agent_may_add_to_new_room,
    require_agent_may_invite,
    with_subagents,
)
from switch_core.room_policy import (
    FIXED_MEMBERSHIP,
    RoomAction,
    RoomCaller,
    RoomPermissionError,
)
from switch_core.room_read_only import RoomReadOnly
from switch_core.room_schedules import (
    TEXT_LIMIT,
    ScheduleError,
    ScheduleLimits,
    addressed_first_run,
    first_run,
    report_schedule_created,
    report_schedule_removed,
)
from switch_core.room_service import (
    MembershipFixed,
    RemovalMiss,
    names_the_owner,
    require_membership_changeable_from_outside,
)
from switch_core.room_wide_mention import (
    ROOM_WIDE_TARGET,
    is_reserved_mention_name,
    reject_reserved_mention_name,
    room_wide_mention_content,
)
from switch_core.security_events import SecuritySignal, log_security_event
from switch_core.sessions.attachments import normalise_mime_type
from switch_core.skills_service import note_rooms_used
from switch_core.telemetry import TelemetryService, emit_after_commit, emit_safely
from switch_core.telemetry.agent_replies import report_agent_reply
from switch_core.telemetry.ages import age_days
from switch_core.telemetry.attribution import current_attribution
from switch_core.telemetry.buddies import Buddy, as_owners, find_buddy
from switch_core.telemetry.milestones import current_template_run, reach
from switch_core.telemetry.origins import BUDDY_TEMPLATE_ID
from switch_core.telemetry.service import emit_safely_as
from switch_core.telemetry.snapshot import normalise_known_agent_type
from switch_core.tenant_context import current_tenant_id, tenant_scope
from switch_core.text_limits import AGENT_NAME_MAX_CHARS, check_length
from switch_core.transport import (
    TransportError,
)
from switch_core.transport.content import CROSS_ROOM_POST_KEY
from switch_core.trust.attachments import check_attachments
from switch_core.trust.client import (
    GuardrailBlockedError,
    NullTrustClient,
    TrustCheckResult,
    TrustClient,
    TrustOutcome,
    check_message,
    trust_annotation,
    trust_is_active,
)
from switch_core.trust.identity import TrustAgent, agent_label
from switch_core.ui_spec import UI_CONTENT_KEY, UISpec, trust_text

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.agent_runs import RunService
    from switch_core.bridges.agent.protocol.agent_management import (
        AgentManagementPort,
    )
    from switch_core.bridges.collaboration.install_service import (
        MessagingInstallService,
    )
    from switch_core.bridges.collaboration.lifecycle_service import (
        CollaborationBridgeLifecycleService,
    )
    from switch_core.clients.actor import Actor
    from switch_core.clients.client_lifecycle_service import ClientLifecycleService
    from switch_core.config import SwitchConfig
    from switch_core.connections.broker import ServiceBroker
    from switch_core.db.stores.agent_session_store import AgentSessionStore
    from switch_core.db.stores.agent_store import AgentStore
    from switch_core.db.stores.api_key_store import ApiKeyStore
    from switch_core.db.stores.collaboration_bridge_store import (
        CollaborationBridgeStore,
    )
    from switch_core.db.stores.external_user_store import ExternalUserStore
    from switch_core.db.stores.room_store import RoomStore
    from switch_core.decision.settings import DecisionAvailability
    from switch_core.gateway.invite_mail import InviteMailer
    from switch_core.gateway.schemas import AgentAddressing, AgentDetail
    from switch_core.organization_directory import OrganizationDirectory
    from switch_core.plugins.item_files import ItemFiles
    from switch_core.plugins.items import RoomItems
    from switch_core.plugins.packages import PluginPackages
    from switch_core.plugins.service import Plugins
    from switch_core.room_service import RoomCreateResult, RoomService
    from switch_core.rooms_yaml import RoomYamlService
    from switch_core.session_activity.outcomes import ApprovalOutcomes


def _model_spec_metadata(spec: ModelSpec) -> dict[str, Any] | None:
    """Persist optional `provider` and `display_name` on `Model.metadata_`."""
    meta: dict[str, Any] = {}
    if spec.provider and spec.provider.strip():
        meta["provider"] = spec.provider.strip()
    if spec.display_name and spec.display_name.strip():
        meta["display_name"] = spec.display_name.strip()
    return meta or None


logger = logging.getLogger(__name__)

_ROOM_ITEMS = RoomItemStore()

LIST_ALL_ROOMS_MAX = 500


# The line an agent's session host posts in the agent's name for a turn that
# completed without the agent posting anything (`unpostedReply` in the host).
# Switch Console's chat reads the same words, so the body is kept as written.
HOST_NO_REPLY_LINE = "I finished without replying."


def is_host_no_reply(content: str) -> bool:
    """Whether a post is the host's no-reply line rather than the agent's own
    words. It is marked as said for the agent (`SAID_FOR_AGENT_FLAG`) and not
    metered, so it is neither a message the agent sent nor something the
    tenant pays for, and a turn that ends with only it posted is `no_reply`.

    The host posts through the agent's own `post_message`, so Switch cannot
    tell its line from the agent writing the same words: only the exact line
    is recognised, which carries nothing an agent could use it to post for
    free. The line for a failed turn, which goes on to say why in free text,
    stays the agent's message, metered as before; that turn is `error`
    whatever it posted."""
    return content == HOST_NO_REPLY_LINE


def _encode_room_cursor(created_at: datetime | str, room_id: str) -> str:
    stamp = created_at.isoformat() if isinstance(created_at, datetime) else created_at
    raw = json.dumps([stamp, room_id]).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode_room_cursor(cursor: str) -> tuple[datetime, str]:
    """A `list_all_rooms` cursor's position. It only says where a page starts
    in this tenant's own rooms, so a cursor from elsewhere moves a page and
    reveals nothing."""
    try:
        created_at, room_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return datetime.fromisoformat(created_at), str(room_id)
    except (ValueError, TypeError) as exc:
        raise ValueError("cursor is not one list_all_rooms returned") from exc


# \A and \Z rather than ^ and $: Python's $ also matches before a single
# trailing newline, which would let an identifier carry a line break.
_VALID_NAME_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]*\Z")
VALID_AGENT_NAME_RE = _VALID_NAME_RE

# A hard ceiling on one read_context call, whatever limit the caller asks for.
# History comes from a single indexed query now, so the only thing this guards
# is the size of the response.
HISTORY_MAX_LIMIT = 500


def _from_epoch_ms(when: int | None) -> datetime | None:
    if when is None:
        return None
    return datetime.fromtimestamp(when / 1000, tz=UTC)


def _trust_feedback(
    verdict: TrustOutcome | None,
    delivered: str | None,
    alert: tuple[str, TrustOutcome] | None,
    notice_error: str | None,
    card_dropped: bool,
) -> TrustFeedback | None:
    """What to tell an agent Switch Trust did to the text it sent, or None
    when it let the text through unflagged. `card_dropped` is set when it
    redacted the text of the message's card, which was then not sent.

    `verdict` is Switch Trust's outcome for the text (None when it was not
    checked), `alert` the notice due under the message, if any, and
    `notice_error` why that notice was not posted (None once it was). A
    redaction can leave the words as they were, so it is told from the
    verdict rather than from the delivered text differing from the sent."""
    note = alert[0] if alert is not None and notice_error is None else None
    alerted: Literal["alerted", "errored"] | None = None
    if alert is not None:
        alerted = "alerted" if alert[1] == "alerted" else "errored"
    if verdict == "redacted" or card_dropped:
        return TrustFeedback(
            outcome="redacted",
            delivered=delivered,
            alert=alerted,
            note=note,
            notice_error=notice_error,
            card="dropped" if card_dropped else None,
        )
    if alerted is None:
        return None
    return TrustFeedback(
        outcome=alerted,
        delivered=None,
        note=note,
        notice_error=notice_error,
    )


def _elided_root(root_id: str) -> dict[str, Any]:
    """A stand-in for a thread root with no recorded row.

    Dropping the thread would lose its replies as well, so the root is named
    and marked elided instead — visibly incomplete rather than quietly absent.
    """
    logger.warning("No recorded thread root %s; returning an elided stub", root_id)
    return {
        "id": root_id,
        "kind": "message",
        "sender": None,
        "sender_name": None,
        "body": None,
        "timestamp": None,
        "elided": True,
    }


class AgentClientNotRunning(ValueError):
    """The agent's client is not running in Core yet (just after a restart):
    a post can be sent again shortly. A ValueError, as before, for every
    caller that already handles one."""


class AgentExistsError(Exception):
    """Raised when registering an agent whose name is already taken and the
    caller did not opt into re-registration via ``overwrite=True``."""


class AgentRenameRefused(ValueError):
    """A rename Switch will not do, with the reason in words a person can act
    on."""


@dataclass(frozen=True)
class AgentRenameResult:
    """What a rename did.

    `bridge_failures` names each chat platform that could not be updated, with
    why: the rename stands in Switch, and the platform catches up when its
    bridge next starts. `templates_mentioning_old_name` lists saved templates
    whose text still says the old name, which a rename does not rewrite."""

    agent_id: str
    old_name: str
    new_name: str
    display_name: str | None
    bridge_failures: list[str]
    templates_mentioning_old_name: list[str]


@dataclass(frozen=True)
class AgentDeletionResult:
    """What a delete left outstanding: each chat platform whose clean-up
    failed, with why. The agent is gone either way; the platform finishes the
    clean-up when its bridge next starts."""

    bridge_failures: list[str]


def _describe_room(room: Room) -> RoomDescriptor:
    return RoomDescriptor(
        id=room.id,
        name=room.name,
        description=room.description,
        transport_room_id=room.transport_room_id,
        matrix_room_id=room.transport_room_id,
        archived=room.archived_at is not None,
        frozen=room.frozen_at is not None,
        bridge_id=room.bridge_id,
        room_kind=room_kind_of(room),
    )


def _require_postable(room: RoomDescriptor) -> None:
    if room.frozen:
        raise RoomReadOnly(room.name, "frozen")
    if room.archived:
        raise RoomReadOnly(room.name, "archived")


def _trust_agent(client: AgentActor) -> TrustAgent:
    """The agent a message `client` sends is checked as: the one the agent
    inventory describes (`trust/inventory.py`)."""
    agent = client.agent
    return TrustAgent(
        agent_id=agent.id, label=agent_label(agent.name, agent.display_name)
    )


def _member_mentions(
    body: str, named: dict[str, ParticipantDescriptor]
) -> dict[str, object]:
    """What a message records of the workspace members it names, as a Switch
    chat's own send does (`MENTIONS_KEY`): who they are, their names, which no
    agent's name then matches, and where each `@name` is written, counted in
    UTF-16 code units."""
    spans = []
    for name, person in named.items():
        at = body.index(f"@{name}")
        spans.append(
            {
                "kind": "user",
                "id": person.id,
                "offset": len(body[:at].encode("utf-16-le")) // 2,
                "length": len(f"@{name}".encode("utf-16-le")) // 2,
            }
        )
    return {
        "user_ids": [person.id for person in named.values()],
        "person_names": sorted(named),
        "spans": spans,
    }


class AgentCore:
    # Class-level defaults: several tests assemble a minimal instance without
    # `__init__`, and `emit_safely` treats None as "report nothing".
    telemetry: TelemetryService | None = None
    sessions: SessionReporter = SessionReporter(None)
    quotas: CreationQuotas = UNLIMITED
    # None only for the minimal instances tests assemble; the server always
    # supplies it, and a stream without it simply carries no approval outcomes.
    approval_outcomes: ApprovalOutcomes | None = None
    # Same reason: a minimal test instance gets a client that allows everything
    # rather than one that needs real config to construct.
    trust_client: TrustClient = NullTrustClient()
    # Same reason: a minimal test instance keeps nothing and reads every
    # check from the database. The server supplies the process's one cache.
    room_access: RoomAccessCache = RoomAccessCache(ttl_seconds=0, max_entries=1)
    message_store: MessageStore = MessageStore()
    # Told (tenant_id, agent_id) just before an agent is deleted, while its row
    # still exists. Set by the process wiring when something outside Core keeps
    # state about agents that a cascade alone would drop without telling anyone.
    _agent_removal_listener: Callable[[str, str], Awaitable[None]] | None = None
    # Told (tenant_id, agent_id, old_name) just after an agent is renamed, for
    # state outside Core that was derived from the old name.
    _agent_rename_listener: Callable[[str, str, str], Awaitable[None]] | None = None
    # The credential broker, set by the process wiring when service
    # connections are on; None means they are off, and nothing can be granted.
    service_broker: ServiceBroker | None = None
    # Deletions and changes agents have asked for, waiting for a person to
    # confirm with `!delete-agent … confirm` or `!agent-change … confirm`. Set
    # by the process wiring, shared with the admin client that runs those.
    agent_requests: AgentRequests | None = None
    # Agent management's implementation for the bound workspace, or None where
    # it is off (`operations.agent_management.management_port`). Set by the
    # process wiring when management is installed; None means it never was.
    management_port: Callable[[], AgentManagementPort | None] | None = None
    # The messaging apps this server registered as its own, set by the process
    # wiring; None when it registered none, the ordinary case.
    install_service: MessagingInstallService | None = None
    # What sends invitation e-mails, set by the process wiring when this
    # server has a mail relay; None means invitations go out as links only.
    invite_mailer: InviteMailer | None = None
    # Where the workspace's organization may keep its members (WorkOS), set
    # by the process wiring; None is the same as no directory.
    organization_directory: OrganizationDirectory | None = None
    # Told (tenant_id, room_id) for each room a deleted agent was in, after it
    # is gone, so whatever follows rooms' agents can catch up at once.
    _room_agents_listener: Callable[[str, list[str]], Awaitable[None]] | None = None
    # Told (tenant_id, agent_id) after an agent's icon or display name changes,
    # so whatever shows them can refresh.
    _agent_profile_listener: Callable[[str, str], Awaitable[None]] | None = None
    # Puts a person in a room as a Console member: (tenant_id, actor, room_id,
    # target_user_id). Set by the process wiring to the chats service's.
    _member_adder: Callable[[str, User, str, str], Awaitable[Room]] | None = None
    # Raises the ChatError `_member_adder` would refuse that person with:
    # (tenant_id, user_id). Wired with it.
    _member_join_check: Callable[[str, str], Awaitable[None]] | None = None
    # Posts a person's message in a room they are in: (tenant_id, author,
    # room_id, body). Wired with them.
    _member_poster: Callable[[str, User, str, str], Awaitable[None]] | None = None
    # Places rooms' items (`plugins/items.py`), set by the process wiring;
    # None where nothing set it, and a template's items are refused.
    room_items: RoomItems | None = None
    # Keeps files for Switch-kept items (`plugins/item_files.py`), set by the
    # process wiring beside `room_items`.
    item_files: ItemFiles | None = None
    # How a room's routing is checked and set (`decision/settings.py`), set by
    # the process wiring; None where nothing set it, and a template's routing
    # is refused.
    decisions: DecisionAvailability | None = None
    # The plug-ins installed in each workspace (`plugins/service.py`), set by
    # the process wiring; None where nothing set it, and anything about a
    # plug-in is refused.
    plugins: Plugins | None = None
    # The packages of plug-ins Switch hosts (`plugins/packages.py`), set by
    # the process wiring with `plugins`.
    plugin_packages: PluginPackages | None = None

    def __init__(
        self,
        *,
        agent_store: AgentStore,
        agent_session_store: AgentSessionStore,
        room_store: RoomStore,
        room_service: RoomService,
        client_lifecycle: ClientLifecycleService,
        collab_lifecycle: CollaborationBridgeLifecycleService,
        event_buffer: EventBuffer,
        connections: AgentConnectionRegistry,
        resource_service: ResourceService,
        api_key_store: ApiKeyStore,
        api_key_cache: ApiKeyCache,
        external_user_store: ExternalUserStore,
        bridge_store: CollaborationBridgeStore,
        session_factory: async_sessionmaker[AsyncSession],
        config: SwitchConfig,
        approval_outcomes: ApprovalOutcomes,
        trust_client: TrustClient,
        room_access: RoomAccessCache | None = None,
        telemetry: TelemetryService | None = None,
    ) -> None:
        self.telemetry = telemetry
        if room_access is not None:
            self.room_access = room_access
        self.trust_client = trust_client
        self.approval_outcomes = approval_outcomes
        # Pairs session start with session end. Held here because the handler
        # that starts a session and the registry listener that ends one must
        # be the same object — an end is reported only for a start this saw.
        self.sessions = SessionReporter(telemetry, connections, session_factory)
        self.agent_store = agent_store
        self.agent_session_store = agent_session_store
        self.agent_runtime_state_store = AgentRuntimeStateStore()
        self.room_role_store = RoomRoleStore()
        self.room_group_store = RoomGroupStore()
        self.message_store = MessageStore()
        self.budget_guard = BudgetGuard(BudgetStore())
        self.user_store = UserStore()
        self.room_store = room_store
        self.room_service = room_service
        self.client_lifecycle = client_lifecycle
        self.collab_lifecycle = collab_lifecycle
        self.event_buffer = event_buffer
        # Injected, not constructed: more than one AgentCore exists in a
        # running server, and a connection registered through one must be
        # visible to all of them. Owning a registry here would split the live
        # connection set in two.
        self.connections = connections
        self.resource_service = resource_service
        self.api_key_store = api_key_store
        # Shared with the bearer-auth middleware for the same reason as
        # `connections`: a key this service rotates must stop authenticating
        # requests on every door at once.
        self.api_key_cache = api_key_cache
        self.external_user_store = external_user_store
        self.bridge_store = bridge_store
        self.session_factory = session_factory
        self.config = config
        self.quotas = CreationQuotas.from_config(config)

    # ── Registration ──────────────────────────────────────────────────────────

    async def register_agent(
        self,
        *,
        name: str,
        description: str,
        icon_url: str | None = None,
        display_name: str | None = None,
        connector_type: str,
        integration_profile: IntegrationProfile,
        tools: list[ToolSpec] | None = None,
        models: list[ModelSpec] | None = None,
        metadata: dict[str, Any] | None = None,
        owner_id: str,
        parent_agent_id: str | None = None,
        oauth_client_id: str | None = None,
        overwrite: bool = False,
        current_api_key: str | None = None,
        addressing_policy: AddressingPolicy | None = default_agent_policy(),
        registration_path: str = "other",
        placement: str = "none",
        from_template: bool = False,
    ) -> RegistrationResult:
        """Register or re-register an agent.

        The caller resolves ``owner_id``: the gateway from the signed-in
        person, the HTTP registration endpoint from the registration token.

        ``parent_agent_id`` links this agent as a child of another (a Claude
        Code subagent registered under the user's main agent); None for an
        ordinary top-level agent.

        ``addressing_policy`` is who may address a new agent. It defaults to
        `default_agent_policy`: the owner and the owner's own agents, from any
        room. Pass another policy to choose differently, or None for an agent
        anyone may address. Re-registration leaves an existing agent's policy
        alone either way.

        If an agent with this name already exists, the call fails with
        ``AgentExistsError`` unless ``overwrite=True`` is passed. Re-registering
        rotates the API key and replaces the integration profile, so callers
        must explicitly opt in. Re-registering an agent added with the shared
        registration token also needs ``current_api_key``: the agent's own key,
        or, for a subagent, its parent's. That token is shared by people with
        nothing in common, so holding it does not show the agent is yours.

        ``icon_url`` is the agent's icon as an absolute https URL, or None for
        no icon. On re-registration None leaves any existing icon alone rather
        than clearing it, so re-registering an agent does not silently discard
        a picture the owner chose. With third-party avatars off, an icon on
        one of those services counts as None (`drop_third_party_avatar`).

        ``display_name`` is the human-readable label shown beside the machine
        identifier ``name``, or None for none. It behaves like ``icon_url`` on
        re-registration: None keeps whatever the agent already has.

        Raises:
            ValueError: name is invalid (lowercase alphanumeric, dots, hyphens,
                or underscores — no spaces), or is a room-wide mention word
                and no agent already has it.
            RuntimeError: no tenant is bound. Checked before anything is
                written, because the agent's row and its bridge identities
                both belong to a tenant and neither can be placed without one.
            InvalidIconUrl: ``icon_url`` is malformed or points somewhere unsafe.
            InvalidDisplayName: ``display_name`` is over-long or unsafe to render.
            QuotaExceeded: a new agent past its owner's or the workspace's
                quota (`quotas.py`). A ValueError, so every caller refuses it
                as it does a bad name, with the reason.
            AgentExistsError: agent with this name exists and ``overwrite`` is
                False, or the existing agent is owned by another user
                (``agents.name`` is unique per tenant, but re-registration
                stays within the owner's tenant), or it was added with the
                shared registration token and ``current_api_key`` is neither
                its key nor its parent's.
        """
        if not _VALID_NAME_RE.match(name):
            raise ValueError(
                f"Invalid agent name: {name!r}. "
                "Use only lowercase letters, digits, dots, hyphens, and underscores."
            )
        check_length("An agent name", name, AGENT_NAME_MAX_CHARS)

        tenant_id = current_tenant_id()
        if tenant_id is None:
            raise RuntimeError(
                "register_agent requires a bound tenant; the agent's row and "
                "its bridge identities both belong to one"
            )

        validated_icon_url = drop_third_party_avatar(
            normalise_icon_url(icon_url),
            third_party_avatars=self.config.third_party_avatars_enabled,
        )
        validated_display_name = normalise_display_name(display_name)

        tool_specs = tools or []
        model_specs = models or []
        profile_data = integration_profile.model_dump()
        agent_type = integration_profile.connection_model

        api_key = secrets.token_urlsafe(32)
        api_key_hash = hashlib.sha256(api_key.encode()).hexdigest()
        encrypted_key = self.config.keyring.encrypt(api_key)

        # Reported only for a genuinely new agent: a re-registration rotates a
        # key on an agent that already existed, and counting it would make a
        # CLI that re-registers on every launch look like adoption.
        newly_registered = False

        async with self.session_factory() as session:
            await self.agent_store.lock_name(session, name)
            existing = await self.agent_store.get_by_name(session, name)
            if existing and not overwrite:
                raise AgentExistsError(
                    f"Agent already exists: {name!r}. "
                    "Pass overwrite=True to re-register (rotates API key, "
                    "replaces integration profile)."
                )
            if existing and existing.owner_id != owner_id:
                # `agents.name` is unique per tenant, not globally, but
                # re-registration must still stay inside the caller's own
                # tenant. Overwriting an agent owned by someone else would mint
                # the caller a live API key for that agent (whose owner_id is
                # left unchanged) and delete the real owner's key, i.e. a
                # cross-tenant takeover. Report it as a plain name clash so
                # ownership is never disclosed.
                raise AgentExistsError(
                    f"Agent already exists: {name!r}. "
                    "Pass overwrite=True to re-register (rotates API key, "
                    "replaces integration profile)."
                )
            if (
                existing
                and await acting_owner_id(session, existing) is None
                and not await self._proves_agent(session, existing, current_api_key)
            ):
                raise AgentExistsError(
                    f"Agent already exists: {name!r}. It was added with the "
                    "shared registration token, so re-registering it needs its "
                    "current API key (current_api_key)."
                )
            if existing:
                agent_id = await self._reregister_agent(
                    session=session,
                    existing=existing,
                    api_key_hash=api_key_hash,
                    encrypted_key=encrypted_key,
                    description=description,
                    icon_url=validated_icon_url,
                    display_name=validated_display_name,
                    agent_type=agent_type,
                    connector_type=connector_type,
                    integration_profile=profile_data,
                    metadata=metadata,
                    oauth_client_id=oauth_client_id,
                    owner_id=owner_id,
                    parent_agent_id=parent_agent_id,
                    tools=tool_specs,
                    models=model_specs,
                    registration_path=registration_path,
                )
                logger.info("Re-registered agent: %s (%s)", name, agent_id)
            else:
                # New agents only: one registered under the name before it was
                # reserved keeps reconnecting, and a room-wide mention in a
                # room it belongs to is refused instead.
                reject_reserved_mention_name(name, kind="Agent name")
                await require_agent_room(
                    session, self.quotas, owner_id, parent_agent_id
                )
                agent_id = await self._create_agent(
                    session=session,
                    name=name,
                    description=description,
                    icon_url=validated_icon_url,
                    display_name=validated_display_name,
                    agent_type=agent_type,
                    connector_type=connector_type,
                    integration_profile=profile_data,
                    metadata=metadata,
                    oauth_client_id=oauth_client_id,
                    owner_id=owner_id,
                    parent_agent_id=parent_agent_id,
                    api_key_hash=api_key_hash,
                    encrypted_key=encrypted_key,
                    tools=tool_specs,
                    models=model_specs,
                    addressing_policy=addressing_policy,
                    registration_path=registration_path,
                )
                logger.info("Registered agent: %s (%s)", name, agent_id)
                newly_registered = True

        if newly_registered:
            runtime = normalise_known_agent_type(metadata)
            buddy = await self._acting_buddy(tenant_id)
            # An agent a switch-buddy made is its owner's, as every buddy
            # event is (`telemetry/buddies.py`).
            emit_safely_as(
                self.telemetry,
                "agent_registered",
                as_owners(buddy.owner) if buddy is not None else current_attribution(),
                {
                    "agent_ref": agent_id,
                    "agent_type": agent_type,
                    "known_agent_type": runtime,
                    "registration_path": registration_path,
                    "has_parent": parent_agent_id is not None,
                    "placement": placement,
                    "created_by_buddy": buddy is not None,
                    "from_template": from_template,
                },
            )
            if self.telemetry is not None:
                await self.telemetry.emit_milestone(
                    "first_agent_registered", known_agent_type=runtime
                )
            if parent_agent_id is None:
                self._reach_own_agent_created(owner_id, buddy, from_template)

        async with self.session_factory() as session:
            registered = await self.agent_store.get(session, agent_id)
        if registered is not None:
            await self._create_bridge_identities(tenant_id, agent_identity(registered))

        return RegistrationResult(
            agent_id=agent_id,
            api_key=api_key,
            oauth_client_id=oauth_client_id,
        )

    def _reach_own_agent_created(
        self, owner_id: str | None, buddy: Buddy | None, from_template: bool
    ) -> None:
        """The owner's `own_agent_created` milestone for a new agent that is
        not a switch-buddy (nor a subagent, which its parent made): made by
        their switch-buddy, by a template run, or by them."""
        template = current_template_run()
        if template is not None and template.template_id == BUDDY_TEMPLATE_ID:
            return
        if buddy is not None:
            person, route = buddy.owner, "buddy"
        else:
            person = owner_id
            route = "template" if template is not None or from_template else "manual"
        reach(
            self.telemetry,
            self.session_factory,
            person=person,
            milestone="own_agent_created",
            route=route,
            source=current_attribution().source,
        )

    async def _acting_buddy(self, tenant_id: str) -> Buddy | None:
        """The switch-buddy this request acts for, for telemetry, or None:
        outside an agent's request, while telemetry is off, and when it cannot
        be read, as that is never a reason to fail the call."""
        if self.telemetry is None or not self.telemetry.enabled:
            return None
        _, acting_agent_id = request_actor()
        if acting_agent_id is None:
            return None
        try:
            async with tenant_session(self.session_factory, tenant_id) as session:
                return await find_buddy(session, tenant_id, acting_agent_id)
        except Exception:
            logger.warning(
                "Could not read whether agent %s is a switch-buddy",
                acting_agent_id,
                exc_info=True,
            )
            return None

    async def _create_agent(
        self,
        *,
        session: AsyncSession,
        name: str,
        description: str,
        icon_url: str | None,
        display_name: str | None,
        agent_type: str,
        connector_type: str,
        integration_profile: dict[str, Any],
        metadata: dict[str, Any] | None,
        oauth_client_id: str | None,
        owner_id: str,
        parent_agent_id: str | None,
        api_key_hash: str,
        encrypted_key: str,
        tools: list[ToolSpec],
        models: list[ModelSpec],
        addressing_policy: AddressingPolicy | None,
        registration_path: str,
    ) -> str:
        api_key_record = ApiKey(
            type="agent",
            key_hash=api_key_hash,
            encrypted_key=encrypted_key,
            label=name,
            user_id=owner_id,
        )
        await self.api_key_store.create(session, api_key_record)

        # The client's display name is the agent's identifier, never its
        # human display name: it is stamped on every event as `sender_name`, and
        # the collaboration bridges match on it to recognise an agent's own echo
        # coming back from a platform. A human name here would make an agent
        # re-import its own messages as a stranger.
        client_record = await self.client_lifecycle.create_client(
            client_type="agent",
            display_name=name,
        )

        agent = Agent(
            name=name,
            description=description,
            icon_url=icon_url,
            display_name=display_name,
            agent_type=agent_type,
            connector_type=connector_type,
            integration_profile=integration_profile,
            client_id=client_record.id,
            api_key_id=api_key_record.id,
            owner_id=owner_id,
            parent_agent_id=parent_agent_id,
            oauth_client_id=oauth_client_id,
            metadata_=metadata,
            addressing_policy=(
                addressing_policy.model_dump()
                if addressing_policy is not None
                else None
            ),
        )
        await self.agent_store.create(session, agent)

        for tool_spec in tools:
            await self.agent_store.add_tool(
                session,
                Tool(
                    name=tool_spec.name,
                    description=tool_spec.description,
                    agent_id=agent.id,
                    args_schema=tool_spec.parameters,
                ),
            )
        for model_spec in models:
            await self.agent_store.add_model(
                session,
                Model(
                    name=model_spec.name,
                    description=model_spec.description,
                    agent_id=agent.id,
                    metadata_=_model_spec_metadata(model_spec),
                ),
            )

        await record_audit_event(
            session,
            tenant_id=agent.tenant_id,
            actor_user_id=owner_id,
            action=AuditAction.AGENT_REGISTERED,
            target_type="agent",
            target_id=agent.id,
            details={
                "agent_name": name,
                "agent_type": agent_type,
                "connector_type": connector_type,
                "registration_path": registration_path,
                "parent_agent_id": parent_agent_id,
            },
        )
        await session.commit()
        self.client_lifecycle.start_client(client_record)
        self.client_lifecycle.announce(client_record.tenant_id, [client_record.id])
        return agent.id

    async def is_current_key(
        self, session: AsyncSession, agent: Agent, api_key: str | None
    ) -> bool:
        """Whether `api_key` is `agent`'s live key: what proves an agent added
        with the shared registration token is the caller's, the token alone
        being held by people with nothing in common."""
        if api_key is None:
            return False
        key = await self.api_key_store.get_by_hash(
            session, hashlib.sha256(api_key.encode()).hexdigest()
        )
        return (
            key is not None
            and key.id == agent.api_key_id
            and not key.expired(datetime.now(UTC))
        )

    async def _proves_agent(
        self, session: AsyncSession, agent: Agent, api_key: str | None
    ) -> bool:
        """Whether `api_key` is `agent`'s live key or its parent's: a parent's
        key shows whose its subagents are."""
        if await self.is_current_key(session, agent, api_key):
            return True
        if agent.parent_agent_id is None:
            return False
        parent = await self.agent_store.get(session, agent.parent_agent_id)
        return parent is not None and await self.is_current_key(
            session, parent, api_key
        )

    async def _reregister_agent(
        self,
        *,
        session: AsyncSession,
        existing: Agent,
        api_key_hash: str,
        encrypted_key: str,
        description: str,
        icon_url: str | None,
        display_name: str | None,
        agent_type: str,
        connector_type: str,
        integration_profile: dict[str, Any],
        metadata: dict[str, Any] | None,
        oauth_client_id: str | None,
        owner_id: str,
        parent_agent_id: str | None,
        tools: list[ToolSpec],
        models: list[ModelSpec],
        registration_path: str,
    ) -> str:
        new_api_key_record = ApiKey(
            type="agent",
            key_hash=api_key_hash,
            encrypted_key=encrypted_key,
            label=existing.name,
            user_id=owner_id or existing.owner_id or "",
        )
        await self.api_key_store.create(session, new_api_key_record)

        old_api_key_id = existing.api_key_id
        profile_changed = (icon_url is not None and icon_url != existing.icon_url) or (
            display_name is not None and display_name != existing.display_name
        )
        # An omitted icon keeps whatever the agent already has: re-registration
        # rotates credentials and rebuilds the profile, and callers that know
        # nothing about icons must not wipe one the owner chose.
        icon_fields = {} if icon_url is None else {"icon_url": icon_url}
        # Same for the display name: a client that re-registers on every
        # launch knows nothing about it.
        display_name_fields = (
            {} if display_name is None else {"display_name": display_name}
        )
        await self.agent_store.update(
            session,
            existing.id,
            api_key_id=new_api_key_record.id,
            description=description,
            agent_type=agent_type,
            connector_type=connector_type,
            integration_profile=integration_profile,
            metadata_=metadata,
            oauth_client_id=oauth_client_id,
            parent_agent_id=parent_agent_id,
            **icon_fields,
            **display_name_fields,
        )
        await self.api_key_store.delete(session, old_api_key_id)

        for tool in await self.agent_store.get_tools(session, existing.id):
            await self.agent_store.remove_tool(session, tool.id)
        for tool_spec in tools:
            await self.agent_store.add_tool(
                session,
                Tool(
                    name=tool_spec.name,
                    description=tool_spec.description,
                    agent_id=existing.id,
                    args_schema=tool_spec.parameters,
                ),
            )

        for model in await self.agent_store.get_models(session, existing.id):
            await self.agent_store.remove_model(session, model.id)
        for model_spec in models:
            await self.agent_store.add_model(
                session,
                Model(
                    name=model_spec.name,
                    description=model_spec.description,
                    agent_id=existing.id,
                    metadata_=_model_spec_metadata(model_spec),
                ),
            )

        await record_audit_event(
            session,
            tenant_id=existing.tenant_id,
            actor_user_id=owner_id,
            action=AuditAction.AGENT_REREGISTERED,
            target_type="agent",
            target_id=existing.id,
            details={
                "agent_name": existing.name,
                "agent_type": agent_type,
                "connector_type": connector_type,
                "registration_path": registration_path,
            },
        )
        await session.commit()
        self.api_key_cache.invalidate_agent(existing.id)
        if profile_changed:
            await self._agent_profile_changed(existing.id)
        return existing.id

    def set_agent_removal_listener(
        self, listener: Callable[[str, str], Awaitable[None]]
    ) -> None:
        self._agent_removal_listener = listener

    def set_room_agents_listener(
        self, listener: Callable[[str, list[str]], Awaitable[None]]
    ) -> None:
        self._room_agents_listener = listener

    def set_member_adder(
        self,
        adder: Callable[[str, User, str, str], Awaitable[Room]],
        join_check: Callable[[str, str], Awaitable[None]],
        poster: Callable[[str, User, str, str], Awaitable[None]],
    ) -> None:
        self._member_adder = adder
        self._member_join_check = join_check
        self._member_poster = poster

    def set_agent_profile_listener(
        self, listener: Callable[[str, str], Awaitable[None]]
    ) -> None:
        self._agent_profile_listener = listener

    async def agent_profile_changed(self, agent_id: str) -> None:
        """Tell whoever follows agents' faces that this one's icon or
        display name changed, after a change made outside
        `update_agent_detail`."""
        await self._agent_profile_changed(agent_id)

    async def _agent_profile_changed(self, agent_id: str) -> None:
        if self._agent_profile_listener is not None:
            await self._agent_profile_listener(require_tenant_id(), agent_id)

    async def _create_bridge_identities(
        self, tenant_id: str, agent: AgentIdentity
    ) -> None:
        """Create the agent's platform identity on the bridges of
        `tenant_id` — and only that tenant's bridges.

        The tenant is passed in rather than read from the ambient context so
        that it is the caller's to establish: `register_agent` refuses without
        one before it writes anything. Fanning out to every tenant's bridges
        instead would repeat the cross-tenant identity leak this method exists
        to avoid.
        """
        for collaboration_core in self.collab_lifecycle.bridges_for_tenant(tenant_id):
            try:
                await collaboration_core.adapter.create_agent_identity(agent)
            except Exception:
                logger.warning(
                    "Failed to create bridge identity for %s",
                    agent.name,
                    exc_info=True,
                )

    async def update_bridge_identities(self, agent_id: str) -> list[str]:
        """Tell the tenant's bridges an agent's display name or description
        changed, so platform handles that show them follow. Returns the
        platforms that could not be updated, with why."""
        tenant_id = current_tenant_id()
        if tenant_id is None:
            raise RuntimeError("update_bridge_identities requires a bound tenant")
        async with self.session_factory() as session:
            agent = await self.agent_store.get(session, agent_id)
        if agent is None:
            raise ValueError(f"Agent not found: {agent_id}")
        # A running agent's guardrail checks name it from the row its actor
        # holds, as a rename does (`rename_agent`): here now, and in every
        # other process once they re-read its client.
        actor = self.client_lifecycle.get(agent.client_id)
        if isinstance(actor, AgentActor):
            actor.set_agent(agent)
        self.client_lifecycle.announce(tenant_id, [agent.client_id])
        identity = agent_identity(agent)
        failures: list[str] = []
        for collaboration_core in self.collab_lifecycle.bridges_for_tenant(tenant_id):
            try:
                await collaboration_core.adapter.update_agent_identity(identity)
            except Exception as exc:
                logger.error(
                    "Failed to update %s identity for agent %s",
                    collaboration_core.bridge_type,
                    agent.name,
                    exc_info=True,
                )
                failures.append(f"{collaboration_core.bridge_type}: {exc}")
        return failures

    def set_agent_rename_listener(
        self, listener: Callable[[str, str, str], Awaitable[None]]
    ) -> None:
        self._agent_rename_listener = listener

    async def record_client_declaration(
        self, agent_id: str, connection_id: str, declaration: ClientDeclaration
    ) -> None:
        """Persist what a client last said about itself (CHOO-1865).

        Connections live in memory, so what is running right now dies with the
        process. This is the durable half, and the reason it belongs in Part 1
        at all: raising an `accepts` floor is a decision made offline, and it
        can only be made safely against a record of what is actually deployed.
        Without it the question "what would this break?" has no answer but a
        guess.

        One record per agent, last write wins, stamped with the connection it
        came from. The connection id is what makes it interpretable: an agent
        may hold many connections at once, so without it a second connection
        declaring less looks like the first client having forgotten what it is,
        rather than a different client answering.

        A failure here is logged and swallowed: this is bookkeeping about a
        connection, and losing a version record must never stop an agent
        connecting. It is logged at warning because a persistently silent
        recorder would leave the same blind spot as a client that never
        declared, and that must not pass unnoticed.
        """
        if not declaration.declares_protocol and declaration.version is None:
            return

        record = declaration.as_dict()
        record["connection_id"] = connection_id
        record["recorded_at"] = datetime.now(UTC).isoformat()
        try:
            async with self.session_factory() as session:
                agent = await self.agent_store.get(session, agent_id)
                if agent is None:
                    return
                metadata = (
                    dict(agent.metadata_) if isinstance(agent.metadata_, dict) else {}
                )
                metadata["client_declaration"] = record
                await self.agent_store.update(session, agent_id, metadata_=metadata)
                await session.commit()
        except Exception:
            logger.warning(
                "Could not record the client declaration for agent %s; it will "
                "read as unknown until the next connect",
                agent_id,
                exc_info=True,
            )

    async def update_agent(
        self,
        agent_id: str,
        description: str | None = None,
        integration_profile: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Update agent fields."""
        async with self.session_factory() as session:
            updates: dict[str, object] = {}
            if description is not None:
                updates["description"] = description
            if integration_profile is not None:
                updates["integration_profile"] = integration_profile
            if metadata is not None:
                updates["metadata_"] = metadata

            if updates:
                await self.agent_store.update(session, agent_id, **updates)
                await session.commit()

    async def set_agent_icon(self, agent_id: str, icon_url: str | None) -> None:
        """Set, change, or clear an agent's icon.

        A URL replaces whatever the agent has; ``None`` clears it, leaving the
        agent with no icon so callers fall back to their own default. This is
        deliberately a separate operation from ``update_agent`` rather than
        another optional field on it: there, ``None`` means "leave alone", and
        an icon needs "remove it" to be sayable.

        Raises:
            InvalidIconUrl: the URL is malformed, points somewhere unsafe, or
                is on an avatar service this server has turned off.
            ValueError: no agent with this id exists.
        """
        validated = refuse_third_party_avatar(
            prepare_icon_url(icon_url) if icon_url is not None else None,
            third_party_avatars=self.config.third_party_avatars_enabled,
        )

        async with self.session_factory() as session:
            agent = await self.agent_store.get(session, agent_id)
            if agent is None:
                raise ValueError(f"No such agent: {agent_id}")
            await self.agent_store.update(session, agent_id, icon_url=validated)
            await session.commit()

    async def _remove_bridge_identities(
        self, tenant_id: str, agent: AgentIdentity
    ) -> list[str]:
        """Remove the agent's platform identity from the bridges of
        `tenant_id` — and only that tenant's bridges. Returns each platform
        that could not be cleaned up, with why.

        Unscoped, this is worse than its `_create_bridge_identities` twin:
        deleting an agent in one tenant would delete the platform bot, user
        group, or role of a same-named agent belonging to another tenant. As
        there, the tenant is the caller's to establish — `delete_agent`
        refuses without one before it stops anything.
        """
        failures: list[str] = []
        for collaboration_core in self.collab_lifecycle.bridges_for_tenant(tenant_id):
            try:
                await collaboration_core.adapter.remove_agent_identity(agent)
            except Exception as exc:
                logger.error(
                    "Failed to remove %s identity for agent %s; the bridge "
                    "finishes the clean-up when it next starts",
                    collaboration_core.bridge_type,
                    agent.name,
                    exc_info=True,
                )
                failures.append(f"{collaboration_core.bridge_type}: {exc}")
        return failures

    async def _rename_bridge_identities(
        self, tenant_id: str, old_name: str, agent: AgentIdentity
    ) -> list[str]:
        failures: list[str] = []
        for collaboration_core in self.collab_lifecycle.bridges_for_tenant(tenant_id):
            try:
                await collaboration_core.adapter.rename_agent_identity(old_name, agent)
            except Exception as exc:
                logger.error(
                    "Failed to rename %s identity for agent %s to %s; the bridge "
                    "catches up when it next starts",
                    collaboration_core.bridge_type,
                    old_name,
                    agent.name,
                    exc_info=True,
                )
                failures.append(f"{collaboration_core.bridge_type}: {exc}")
        return failures

    async def rename_agent(
        self, *, agent_id: str, new_name: str, display_name: str | None
    ) -> AgentRenameResult:
        """Change an agent's name, the identifier people type and mention, and
        its display name, the label people read, in one step.

        `display_name` is what the label becomes: pass the current one to keep
        it, and None or a blank string to clear it. The two travel together
        because a label is usually the name written out ("Notes Helper" for
        notes-helper), and renaming one without the other leaves the agent
        reading under its old name everywhere it is shown.

        Everything that points at the agent by id (rooms, roles, aliases,
        tasks, credentials) follows on its own. What carries the name is
        updated here: the agent row, the name its messages are sent under (in
        the database and in the running actor, at once, because bridges
        recognise an agent's own messages by it), paused runs that will wake
        it by name, and its handle on each chat platform. An agent wearing the
        avatar its name generates keeps that avatar.

        Checked before anything is written, so a refusal changes nothing:
        the name's format, that it is free, that it clashes with no alias or
        role in the agent's rooms, and that no chat platform has something
        else under the handle it would need. A platform that fails after the
        write is reported in the result, not raised: the rename stands.

        Raises:
            ValueError: the name is malformed or reserved, the display name is
                unsafe to render (InvalidDisplayName), or no such agent.
            AgentExistsError: another agent has the name.
            AgentRenameRefused: a clash in a room or on a platform, or an agent
                that cannot be renamed (a subagent or a parent of subagents).
            RuntimeError: no tenant is bound.
        """
        (
            tenant_id,
            new_display_name,
            old_name,
            old_display_name,
        ) = await self._prepare_rename(agent_id, new_name, display_name)
        if old_name == new_name:
            if old_display_name == new_display_name:
                return AgentRenameResult(
                    agent_id, old_name, new_name, new_display_name, [], []
                )
            async with self.session_factory() as session:
                await self.agent_store.update(
                    session, agent_id, display_name=new_display_name
                )
                await session.commit()
            failures = await self.update_bridge_identities(agent_id)
            return AgentRenameResult(
                agent_id, old_name, new_name, new_display_name, failures, []
            )

        async with self.session_factory() as session:
            await self.agent_store.lock_name(session, new_name)
            agent = await self.agent_store.get(session, agent_id)
            if agent is None:
                raise ValueError(f"Agent not found: {agent_id}")
            await self._check_renamable(session, agent, new_name)
            columns: dict[str, object] = {
                "name": new_name,
                "display_name": new_display_name,
            }
            # Only where avatars are generated at all: with third-party
            # avatars off there is no generated face to keep.
            if agent.icon_url is None and self.config.third_party_avatars_enabled:
                columns["icon_url"] = generated_icon_url(old_name)
            await self.agent_store.update(session, agent_id, **columns)
            client = await session.get(Client, agent.client_id)
            if client is not None:
                client.display_name = new_name
            await self._rename_in_run_controls(session, old_name, new_name)
            templates = await self._templates_mentioning(session, old_name)
            await session.commit()
            await session.refresh(agent)
            identity = agent_identity(agent)

        actor = await self.client_lifecycle.rename(tenant_id, agent.client_id, new_name)
        if actor is not None:
            # The running agent decides whether a message addresses it from the
            # row it holds, so it has to hold the renamed one now, not after
            # the next message that already matched its old name.
            if isinstance(actor, AgentActor):
                actor.set_agent(agent)
        # Every other process re-reads the agent's client, so its copy of the
        # agent and the bridges it holds take the new name too.
        self.client_lifecycle.announce(tenant_id, [agent.client_id])
        if self._agent_rename_listener is not None:
            await self._agent_rename_listener(tenant_id, agent_id, old_name)
        await self._agent_profile_changed(agent_id)
        bridge_failures = await self._rename_bridge_identities(
            tenant_id, old_name, identity
        )
        logger.info(
            "Renamed agent %s from %s to %s%s",
            agent_id,
            old_name,
            new_name,
            f" ({len(bridge_failures)} platform(s) behind)" if bridge_failures else "",
        )
        return AgentRenameResult(
            agent_id=agent_id,
            old_name=old_name,
            new_name=new_name,
            display_name=new_display_name,
            bridge_failures=bridge_failures,
            templates_mentioning_old_name=templates,
        )

    async def check_rename(
        self, *, agent_id: str, new_name: str, display_name: str | None
    ) -> None:
        """Raise whatever `rename_agent` would refuse with, without changing
        anything, so a caller doing more than a rename can check it first."""
        await self._prepare_rename(agent_id, new_name, display_name)

    async def _prepare_rename(
        self, agent_id: str, new_name: str, display_name: str | None
    ) -> tuple[str, str | None, str, str | None]:
        """Every check a rename makes before it writes. Returns the tenant, the
        display name as it will be stored, and the agent's current name and
        display name."""
        if not _VALID_NAME_RE.match(new_name):
            raise ValueError(
                f"Invalid agent name: {new_name!r}. "
                "Use only lowercase letters, digits, dots, hyphens, and underscores."
            )
        check_length("An agent name", new_name, AGENT_NAME_MAX_CHARS)
        reject_reserved_mention_name(new_name, kind="Agent name")
        new_display_name = normalise_display_name(display_name)
        tenant_id = current_tenant_id()
        if tenant_id is None:
            raise RuntimeError("rename_agent requires a bound tenant")

        async with self.session_factory() as session:
            agent = await self.agent_store.get(session, agent_id)
            if agent is None:
                raise ValueError(f"Agent not found: {agent_id}")
            old_name, old_display_name = agent.name, agent.display_name
            if old_name != new_name:
                await self._check_renamable(session, agent, new_name)

        if old_name != new_name or old_display_name != new_display_name:
            await self._check_platform_names(
                tenant_id, agent_id, new_name, new_display_name
            )
        return tenant_id, new_display_name, old_name, old_display_name

    async def check_display_name(self, agent_id: str, display_name: str | None) -> None:
        """Raise `AgentRenameRefused` when a platform that names the agent
        after its display name has another account holding the name
        `display_name` (already normalised) would give it. Checked as a rename
        is, so the change is refused before it is written rather than leaving
        the agent on the platform's shared bot."""
        tenant_id = current_tenant_id()
        if tenant_id is None:
            raise RuntimeError("check_display_name requires a bound tenant")
        async with self.session_factory() as session:
            agent = await self.agent_store.get(session, agent_id)
        if agent is None:
            raise ValueError(f"Agent not found: {agent_id}")
        if agent.display_name != display_name:
            await self._check_platform_names(
                tenant_id, agent_id, agent.name, display_name
            )

    async def _check_platform_names(
        self, tenant_id: str, agent_id: str, name: str, display_name: str | None
    ) -> None:
        for collaboration_core in self.collab_lifecycle.bridges_for_tenant(tenant_id):
            try:
                await collaboration_core.adapter.check_agent_identity_name(
                    agent_id, name, display_name
                )
            except AgentIdentityConflict as exc:
                raise AgentRenameRefused(str(exc)) from exc

    async def request_agent_deletion(
        self, *, caller_agent_id: str, target_agent_id: str, room_id: str
    ) -> str:
        """Ask, on an agent's behalf, for another agent to be deleted.

        Nothing is deleted here. The request is posted in the room, in the
        thread the caller's turn there answers (`turn_thread`), tagging the
        target's owner by their account on the room's platform
        (`approver_in`), and only a person (the owner or a workspace admin)
        can carry it out, by confirming with `!delete-agent <name> confirm`
        within two minutes. The caller's
        "can manage agents" capability is the operation's to check; these are
        the limits on which agent may be asked for. Returns the target's name.

        Raises:
            PermissionError: the target belongs to another owner.
            AgentRenameRefused: the target is the caller itself, or an agent
                that can manage agents.
            ValueError: no such agent or room.
            RuntimeError: deletion requests are not wired in this process.
        """
        if self.agent_requests is None:
            raise RuntimeError(
                "Agent deletion requests are not available: the process wiring "
                "did not set them up"
            )
        await self.require_same_owner(caller_agent_id, target_agent_id)
        tenant_id = require_tenant_id()
        async with self.session_factory() as session:
            caller = await self.agent_store.get(session, caller_agent_id)
            target = await self.agent_store.get(session, target_agent_id)
            room = await self.room_store.get(session, room_id)
            if caller is None or target is None:
                raise ValueError(f"Agent not found: {target_agent_id}")
            if room is None:
                raise ValueError(f"Room not found: {room_id}")
            if target.id == caller.id:
                raise AgentRenameRefused("An agent cannot ask for its own deletion.")
            if target.can_manage_agents:
                raise AgentRenameRefused(
                    f"Agent '{target.name}' can manage agents itself, so another "
                    "agent cannot ask for it to be deleted. Its owner can delete "
                    "it from the gateway or with `!delete-agent`."
                )
            await record_audit_event(
                session,
                tenant_id=tenant_id,
                actor_user_id=None,
                action=AuditAction.AGENT_DELETION_REQUESTED,
                target_type="agent",
                target_id=target.id,
                details={
                    "agent_name": target.name,
                    "requested_by_agent_id": caller.id,
                    "requested_by_agent_name": caller.name,
                    "room_id": room.id,
                },
            )
            await session.commit()
            target_name, caller_name = target.name, caller.name
            caller_label = agent_label_with_identifier(caller.display_name, caller.name)
            target_label = agent_label_with_identifier(target.display_name, target.name)
            transport_room_id = room.transport_room_id
            thread_root_id = await turn_thread(session, caller, room.id)
            owner = (
                await session.get(User, target.owner_id)
                if target.owner_id is not None
                else None
            )
            approver = (
                await approver_in(session, owner.id, owner.name, room.bridge_id)
                if owner is not None
                else None
            )

        await self.agent_requests.add_async(room_id, target_agent_id, caller_name)
        admin = next(
            (
                c
                for c in self.client_lifecycle.get_by_type("admin", tenant_id)
                if isinstance(c, SystemActor)
            ),
            None,
        )
        if admin is None:
            raise RuntimeError("No admin client is running to post the request")
        who = (
            f"{approver.tagged}, its owner,"
            if approver is not None
            else "The agent's owner"
        )
        await admin.send_admin(
            transport_room_id,
            f"🗑️ **{caller_label}** asks to delete **{target_label}**. Nothing has "
            f"been deleted. {who} or a workspace admin can confirm with "
            f"`!delete-agent {target_name} confirm` within 2 minutes; otherwise "
            "the request lapses.",
            message_type=AdminMessageType.AGENT_LIFECYCLE,
            thread_root_id=thread_root_id,
            extra_content=approver.content() if approver is not None else None,
        )
        logger.info(
            "Agent %s asked to delete agent %s in room %s",
            caller_agent_id,
            target_agent_id,
            room_id,
        )
        return target_name

    async def _check_renamable(
        self, session: AsyncSession, agent: Agent, new_name: str
    ) -> None:
        if agent.parent_agent_id is not None:
            raise AgentRenameRefused(
                f"Agent '{agent.name}' is a subagent; its name comes from its "
                "parent's, so it cannot be renamed on its own."
            )
        if await self.agent_store.get_children(session, [agent.id]):
            raise AgentRenameRefused(
                f"Agent '{agent.name}' has subagents named after it, so it "
                "cannot be renamed yet."
            )
        clash = await self.agent_store.get_by_name_insensitive(session, new_name)
        if clash is not None and clash.id != agent.id:
            raise AgentExistsError(f"Agent already exists: {new_name!r}.")
        low = new_name.lower()
        rooms = await self.room_store.get_rooms_for_agent(
            session, agent.id, include_archived=True
        )
        for room in rooms:
            aliases = await self.room_store.list_aliases(session, room.id)
            if any(
                other != agent.id and alias.lower() == low
                for other, alias in aliases.items()
            ):
                raise AgentRenameRefused(
                    f"'{new_name}' is another agent's alias in room '{room.name}'."
                )
            roles = await self.room_role_store.list_roles(session, room.id)
            if any(role.name.lower() == low for role in roles):
                raise AgentRenameRefused(
                    f"'{new_name}' is the name of a role in room '{room.name}'."
                )

    async def _rename_in_run_controls(
        self, session: AsyncSession, old_name: str, new_name: str
    ) -> None:
        """Paused runs record which agent to wake by name; move them over."""
        result = await session.execute(
            select(Room).where(
                Room.tenant_id == require_tenant_id(),
                Room.run_control["paused_agent_name"].astext == old_name,
            )
        )
        for room in result.scalars().all():
            room.run_control = {
                **(room.run_control or {}),
                "paused_agent_name": new_name,
            }

    async def _templates_mentioning(
        self, session: AsyncSession, name: str
    ) -> list[str]:
        result = await session.execute(
            select(Template.name, Template.content).where(
                Template.tenant_id == require_tenant_id(),
                Template.content.contains(name),
            )
        )
        word = re.compile(rf"(?<![A-Za-z0-9._-]){re.escape(name)}(?![A-Za-z0-9._-])")
        return sorted(
            {tname for tname, content in result.all() if word.search(content)}
        )

    async def delete_agent(
        self,
        *,
        agent_id: str | None = None,
        agent_name: str | None = None,
    ) -> AgentDeletionResult:
        """Delete an agent and clean up all associated state.

        Returns the chat platforms whose clean-up failed. The agent is deleted
        regardless, since leaving it half torn down is worse; each bridge
        retires what was left behind when it next starts.

        Provide exactly one of ``agent_id`` or ``agent_name``.

        Raises:
            ValueError: neither or both selectors were given, or no such agent.
            RuntimeError: no tenant is bound. Checked before the agent is
                stopped, so an unbound caller leaves it running rather than
                half torn down.
        """
        if (agent_id is None) == (agent_name is None):
            raise ValueError(
                "delete_agent requires exactly one of agent_id or agent_name"
            )

        tenant_id = current_tenant_id()
        if tenant_id is None:
            raise RuntimeError(
                "delete_agent requires a bound tenant; the agent's row and its "
                "bridge identities both belong to one"
            )

        async with self.session_factory() as session:
            if agent_id is not None:
                agent = await self.agent_store.get(session, agent_id)
            else:
                assert agent_name is not None
                agent = await self.agent_store.get_by_name(session, agent_name)
        if agent is None:
            ident = agent_id if agent_id is not None else agent_name
            raise ValueError(f"Agent not found: {ident}")

        client_id = agent.client_id
        resolved_id = agent.id
        identity = agent_identity(agent)
        # Captured before the row goes: afterwards there is nothing left to
        # describe what was removed, and "an agent was deleted" without its
        # runtime or its age says almost nothing.
        removed: dict[str, str | int | float | bool | None] = {
            "agent_ref": resolved_id,
            "known_agent_type": normalise_known_agent_type(agent.metadata_),
            "age_days": age_days(agent.created_at),
            "had_parent": agent.parent_agent_id is not None,
        }
        removed["room_count"] = await self._room_count_for(resolved_id)
        room_ids: list[str] = []
        if self._room_agents_listener is not None:
            async with self.session_factory() as session:
                room_ids = list(
                    (
                        await session.execute(
                            select(room_agents.c.room_id).where(
                                room_agents.c.agent_id == resolved_id
                            )
                        )
                    ).scalars()
                )
        if self._agent_removal_listener is not None:
            await self._agent_removal_listener(tenant_id, resolved_id)
        await self.client_lifecycle.stop(client_id)
        try:
            self.event_buffer.remove(resolved_id)

            bridge_failures = await self._remove_bridge_identities(tenant_id, identity)

            # One transaction for the agent and its client, stopped above; see
            # `ClientLifecycleService.delete_record`.
            async with self.session_factory() as session:
                await self.agent_store.delete(session, resolved_id)
                await self.client_lifecycle.delete_record(session, client_id)
                await session.commit()
        except BaseException:
            # A deletion that did not commit leaves the agent in place, and
            # its client must not stay stopped here.
            self.client_lifecycle.deletion_failed(client_id)
            raise
        self.client_lifecycle.announce(tenant_id, [client_id])
        self.api_key_cache.invalidate_agent(resolved_id)
        # Its connections end with it, here and in whichever process holds
        # one: their rows went with its row. After its key is dropped, so a
        # client told cannot open another.
        await self.connections.agent_deleted(resolved_id)
        if self._room_agents_listener is not None:
            await self._room_agents_listener(tenant_id, room_ids)

        emit_safely(self.telemetry, "agent_deleted", removed)
        return AgentDeletionResult(bridge_failures=bridge_failures)

    async def _room_count_for(self, agent_id: str) -> int:
        """How many rooms an agent is in, for reporting only.

        Never raises, and skipped when nothing is listening: this exists to
        label an analytics event, and deleting an agent must not fail because
        a count did.
        """
        if self.telemetry is None:
            return 0
        try:
            async with self.session_factory() as session:
                return len(await self.room_store.get_rooms_for_agent(session, agent_id))
        except Exception:
            logger.warning(
                "Could not count rooms for agent %s while reporting its "
                "deletion; reporting 0.",
                agent_id,
                exc_info=True,
            )
            return 0

    # ── Rooms ──────────────────────────────────────────────────────────────────

    async def get_room(self, room_id: str) -> RoomDescriptor:
        """Get room info. Raises ValueError if not found."""
        async with self.session_factory() as session:
            room = await self.room_store.get(session, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        return _describe_room(room)

    async def require_room_member(self, agent_id: str, room_id: str) -> RoomDescriptor:
        """Get room and verify agent is a member. Raises PermissionError if not."""
        tenant_id = current_tenant_id()
        if tenant_id is not None:
            held = self.room_access.member(tenant_id, agent_id, room_id)
            if held is not None:
                return held
        async with self._bound_session() as session:
            return await self._room_member_in(session, agent_id, room_id)

    async def member_room_ids(self, agent_id: str) -> set[str]:
        """The ids of every room the agent is a member of, archived ones too."""
        async with self._bound_session() as session:
            return (await self.room_store.room_ids_by_agent(session, [agent_id]))[
                agent_id
            ]

    def _bound_session(self) -> AbstractAsyncContextManager[AsyncSession]:
        """A session for the bound tenant: the one a `shared_tenant_session`
        block lends this task, if it is inside one, so a caller can put
        several reads in one transaction."""
        tenant_id = current_tenant_id()
        if tenant_id is None:
            return self.session_factory()
        return tenant_session(self.session_factory, tenant_id)

    async def require_room_poster(self, agent_id: str, room_id: str) -> RoomDescriptor:
        """`require_room_member`, and raise `RoomReadOnly` if the room is
        frozen or archived and `BudgetExceeded` if the agent has reached a
        budget covering it. One session for all of it, so a post still costs
        one pool checkout.

        The read-only check here is the early answer, before Switch Trust or
        an upload runs; the router refuses the row itself as well
        (`room_read_only.py`), so a descriptor held a moment too long cannot
        let a post through."""
        tenant_id = require_tenant_id()
        access = self.room_access
        room = access.member(tenant_id, agent_id, room_id)
        if room is not None:
            _require_postable(room)
        if room is not None and access.unbudgeted(tenant_id, agent_id):
            return room
        async with self.session_factory() as session:
            if room is None:
                room = await self._room_member_in(session, agent_id, room_id)
                _require_postable(room)
            ticket = access.ticket()
            covered = await self.budget_guard.require_within(
                session, tenant_id=tenant_id, agent_id=agent_id, room_id=room_id
            )
        if not covered:
            access.put_unbudgeted(tenant_id, agent_id, ticket)
        return room

    async def _room_member_in(
        self, session: AsyncSession, agent_id: str, room_id: str
    ) -> RoomDescriptor:
        tenant_id = current_tenant_id()
        if tenant_id is not None:
            held = self.room_access.member(tenant_id, agent_id, room_id)
            if held is not None:
                return held
        ticket = self.room_access.ticket()
        found = await self.room_store.get_with_membership(session, room_id, agent_id)
        if found is None:
            raise ValueError(f"Room not found: {room_id}")
        room, is_member = found
        if not is_member:
            raise PermissionError("Agent is not a member of this room")
        described = _describe_room(room)
        if tenant_id is not None:
            self.room_access.put_member(tenant_id, agent_id, described, ticket)
        return described

    async def list_rooms(
        self, agent_id: str, *, include_archived: bool = False
    ) -> list[RoomDescriptor]:
        """List all rooms the agent is a member of.

        Archived rooms are excluded unless `include_archived` is set.
        """
        async with self.session_factory() as session:
            rooms = await self.room_store.get_rooms_for_agent(
                session, agent_id, include_archived=include_archived
            )
        return [_describe_room(r) for r in rooms]

    async def list_participants(self, room_id: str) -> list[ParticipantDescriptor]:
        """List all agents and people in a room. Its people are the accounts
        in its channel on a messaging app, or, in a room on none, the members
        of the workspace in it, each by their Switch name."""
        async with self.session_factory() as session:
            room = await self.room_store.get(session, room_id)
            members = (
                (await self.room_store.member_users_by_room(session, [room_id])).get(
                    room_id, []
                )
                if room is not None and people_are_members(room)
                else []
            )
            agent_ids = await self.room_store.get_agent_ids(session, room_id)
            agents: list[Agent] = []
            for aid in agent_ids:
                agent = await self.agent_store.get(session, aid)
                if agent is not None:
                    agents.append(agent)
            statuses = await self._compute_statuses(session, agents, room_id)
            external_users = await self.external_user_store.get_by_room(
                session, room_id
            )
            # role_id -> live holder agent_ids, plus role_id -> name. Each agent
            # holds at most one role (unique agent_id), so the inverse map is
            # well-defined even for shared roles with several holders.
            live_holders = await self.room_role_store.live_holders_for_room(
                session, room_id, self.connections.live_connection_ids()
            )
            roles = await self.room_role_store.list_roles(session, room_id)
            role_name_by_id = {r.id: r.name for r in roles}
            room_role_by_agent: dict[str, str] = {
                holder: role_name_by_id[rid]
                for rid, holder_ids in live_holders.items()
                if rid in role_name_by_id
                for holder in holder_ids
            }
            alias_by_agent = await self.room_store.list_aliases(session, room_id)
        result: list[ParticipantDescriptor] = []
        for agent in agents:
            result.append(
                ParticipantDescriptor(
                    id=agent.id,
                    name=agent.name,
                    type="agent",
                    agent_type=agent.agent_type,
                    display_name=agent.display_name,
                    status=statuses[agent.id],
                    room_role=room_role_by_agent.get(agent.id),
                    alias=alias_by_agent.get(agent.id),
                )
            )
        for user in external_users:
            result.append(
                ParticipantDescriptor(
                    id=user.id,
                    name=user.external_username,
                    type="user",
                )
            )
        result.extend(
            ParticipantDescriptor(id=user_id, name=name, type="user")
            for user_id, name in members
        )
        return result

    async def _compute_statuses(
        self,
        session: AsyncSession,
        agents: list[Agent],
        room_id: str,
    ) -> dict[str, AgentStatus]:
        return await compute_agent_statuses(
            session, agents, room_id, self.agent_session_store, self.connections
        )

    async def get_agent_statuses_by_name(
        self,
        room_id: str,
        agent_names: list[str],
    ) -> dict[str, AgentStatus]:
        """Return status keyed by agent name. Unknown names are omitted."""
        async with self.session_factory() as session:
            agents = await self.agent_store.get_by_names(session, agent_names)
            statuses = await self._compute_statuses(session, agents, room_id)
        return {a.name: statuses[a.id] for a in agents}

    async def get_agent_statuses_by_ids(
        self,
        room_id: str,
        agent_ids: list[str],
    ) -> dict[str, AgentStatus]:
        """Return status keyed by agent id. Unknown ids are omitted."""
        if not agent_ids:
            return {}
        async with self.session_factory() as session:
            return await self.get_agent_statuses_by_ids_in_session(
                session, room_id, agent_ids
            )

    async def get_agent_statuses_by_ids_in_session(
        self,
        session: AsyncSession,
        room_id: str,
        agent_ids: list[str],
    ) -> dict[str, AgentStatus]:
        """`get_agent_statuses_by_ids` for a caller that already holds a session.

        A request handler with its own open transaction must use this: taking a
        second checkout while holding the first makes the request queue against
        the pool for a slot it is itself occupying.
        """
        if not agent_ids:
            return {}
        result = await session.execute(select(Agent).where(Agent.id.in_(agent_ids)))
        agents = list(result.scalars().all())
        return await self._compute_statuses(session, agents, room_id)

    async def get_agent_status(self, agent_id: str, room_id: str) -> AgentStatus:
        async with self.session_factory() as session:
            agent = await self.agent_store.get(session, agent_id)
            if agent is None:
                raise ValueError(f"Agent {agent_id} not found")
            statuses = await self._compute_statuses(session, [agent], room_id)
        return statuses[agent_id]

    # ── Messaging ──────────────────────────────────────────────────────────────

    async def _post_agent_notice(
        self, client: Any, transport_room_id: str, body: str
    ) -> None:
        """Best-effort post of an activity notice from the agent's own client
        identity. Used to announce resource-manager-driven side effects (e.g.
        room-document mutations) in a way that flows through collaboration
        bridges — the resource manager isn't a bridge participant, so its own
        notices wouldn't reach Slack/Mattermost."""
        try:
            await client.send_message(
                transport_room_id,
                body,
                metered=False,
                extra_content={SAID_FOR_AGENT_FLAG: True},
            )
        except Exception:
            logger.exception(
                "Failed to post agent activity notice to %s", transport_room_id
            )

    async def _enforce_trust(
        self,
        room: RoomDescriptor,
        content: str,
        thread_root_id: str | None,
        client: AgentActor,
    ) -> tuple[str, tuple[str, TrustOutcome] | None, TrustOutcome]:
        """Check agent-authored content against Switch Trust before it is
        sent. Returns the content to actually send — unchanged or redacted —
        and, on an ALERTED/ERRORED verdict, an (annotation, outcome) pair for
        the caller to post as a notice once the real content has actually been
        sent (`_post_trust_alert_notice`, threaded under that send's own
        event_id rather than under this call's pre-send `thread_root_id`, so
        the notice reads as a reply to the flagged message, not to whatever
        thread the agent happened to be posting in), then the verdict itself,
        which the caller reports back to the agent (`_trust_feedback`). Raises
        `GuardrailBlockedError` on a BLOCKED verdict, or on a REDACTED verdict
        Switch Trust gave us nothing to redact with — sending the original
        content then would be indistinguishable from not checking at all —
        having already posted a notice in the room in place of the real
        content."""
        check = await check_message(
            self.trust_client,
            self.session_factory,
            tenant_id=require_tenant_id(),
            role="assistant",
            content=content,
            room_id=room.id,
            agent=_trust_agent(client),
        )
        return await self._apply_trust_check(
            room, content, check, thread_root_id, client
        )

    async def _apply_trust_check(
        self,
        room: RoomDescriptor,
        content: str,
        check: TrustCheckResult,
        thread_root_id: str | None,
        client: AgentActor,
    ) -> tuple[str, tuple[str, TrustOutcome] | None, TrustOutcome]:
        """`_enforce_trust` for a check already made, so a caller can run it
        alongside others (`send_media` checks a caption and its files at
        once)."""
        if check.blocked or (
            check.outcome == "redacted" and check.redacted_content is None
        ):
            await self._post_trust_blocked_notice(room, thread_root_id, client)
            raise GuardrailBlockedError(check)
        if check.redacted_content is not None:
            content = check.redacted_content
        annotation = trust_annotation(check)
        pending_alert = (annotation, check.outcome) if annotation is not None else None
        return content, pending_alert, check.outcome

    async def _enforce_card_trust(
        self,
        room: RoomDescriptor,
        content: str,
        ui: UISpec,
        thread_root_id: str | None,
        client: AgentActor,
    ) -> tuple[str, tuple[str, TrustOutcome] | None, TrustOutcome, UISpec | None]:
        """`_enforce_trust` for a message carrying a card: every string in the
        card (`trust_text`) is checked alongside the body. A card Switch Trust
        blocks, or redacts with nothing to redact with, blocks the whole send
        as the body would. A card it redacts is dropped (returned as None) —
        a card has no redacted form, and its words must not reach the room —
        and the body goes alone. Its alert or error notes join the body's."""
        tenant_id = require_tenant_id()
        body_check, card_check = await asyncio.gather(
            check_message(
                self.trust_client,
                self.session_factory,
                tenant_id=tenant_id,
                role="assistant",
                content=content,
                room_id=room.id,
                agent=_trust_agent(client),
            ),
            check_message(
                self.trust_client,
                self.session_factory,
                tenant_id=tenant_id,
                role="assistant",
                content=trust_text(ui),
                room_id=room.id,
                agent=_trust_agent(client),
            ),
        )
        if card_check.blocked or (
            card_check.outcome == "redacted" and card_check.redacted_content is None
        ):
            await self._post_trust_blocked_notice(room, thread_root_id, client)
            raise GuardrailBlockedError(card_check)
        delivered, body_alert, verdict = await self._apply_trust_check(
            room, content, body_check, thread_root_id, client
        )
        alerts = [body_alert] if body_alert is not None else []
        card_annotation = trust_annotation(card_check)
        if card_annotation is not None:
            alerts.append((card_annotation, card_check.outcome))
        pending_alert: tuple[str, TrustOutcome] | None = None
        if alerts:
            pending_alert = (
                "\n".join(dict.fromkeys(note for note, _ in alerts)),
                "alerted" if any(o == "alerted" for _, o in alerts) else "errored",
            )
        sent_ui = None if card_check.outcome == "redacted" else ui
        return delivered, pending_alert, verdict, sent_ui

    async def _post_trust_blocked_notice(
        self, room: RoomDescriptor, thread_root_id: str | None, client: AgentActor
    ) -> None:
        """Tell the room a response was blocked, in place of sending it."""
        admin = next(
            (
                c
                for c in self.client_lifecycle.get_by_type("admin", require_tenant_id())
                if isinstance(c, SystemActor)
            ),
            None,
        )
        if admin is None:
            return
        try:
            await admin.send_admin(
                room.transport_room_id,
                f"🚫 A response from @{client.agent.name} was blocked by Switch "
                "Trust and was not sent.",
                message_type=AdminMessageType.TRUST_BLOCKED,
                thread_root_id=thread_root_id,
            )
        except Exception:
            logger.warning(
                "Could not post a Switch Trust blocked notice in %s",
                room.id,
                exc_info=True,
            )

    async def _post_trust_alert_notice(
        self,
        room: RoomDescriptor,
        reply_to_event_id: str,
        annotation: str,
        outcome: TrustOutcome,
    ) -> str | None:
        """Tell the room a response was flagged (or could not be fully
        checked), as its own notice threaded under the flagged reply's own
        event id — not the pre-send thread the agent happened to be posting
        in — rather than appended to the reply itself. Mirrors how
        `CollaborationCore._post_sender_notice` threads an ALERTED/ERRORED
        human-authored message under the message that triggered it.

        Returns None once the notice is posted, or why it was not (logged as
        a WARNING), for the sender's `TrustFeedback.notice_error`. A notice
        that fails does not fail the send: the message is already in the
        room."""
        admin = next(
            (
                c
                for c in self.client_lifecycle.get_by_type("admin", require_tenant_id())
                if isinstance(c, SystemActor)
            ),
            None,
        )
        if admin is None:
            logger.warning(
                "No admin client running for %s; dropping a Switch Trust %s "
                "notice that would have been posted there",
                room.id,
                outcome,
            )
            return "no admin client is running to post it"
        message_type = (
            AdminMessageType.TRUST_ALERTED
            if outcome == "alerted"
            else AdminMessageType.TRUST_ERRORED
        )
        try:
            event_id = await admin.send_admin(
                room.transport_room_id,
                annotation,
                message_type=message_type,
                thread_root_id=reply_to_event_id,
            )
        except Exception:
            logger.warning(
                "Could not post a Switch Trust alert notice in %s",
                room.id,
                exc_info=True,
            )
            return "posting it failed"
        if event_id is None:
            logger.warning(
                "Could not post a Switch Trust alert notice in %s: the "
                "transport refused it",
                room.id,
            )
            return "posting it failed"
        return None

    async def _post_role_change_notice(
        self, agent_id: str, tenant_id: str, transport_room_id: str, action: str
    ) -> None:
        """Announce a role assume/release from the acting agent's own client
        identity, so the notice reaches collaboration bridges (Slack/Mattermost)."""
        client = self.client_lifecycle.get_tenant_agent(agent_id, tenant_id)
        if client is None:
            return
        await self._post_agent_notice(client, transport_room_id, f"🎭 {action}.")

    async def _resolve_thread_root(
        self, client: Actor[Any], transport_room_id: str, thread_id: str
    ) -> str:
        """Resolve a caller-supplied thread_id to the actual thread root.

        Threads are flat: every reply relates to a single root. Agents
        may pass any message id in a thread (including a mid-thread reply), so
        we look the event up and, if it is itself an m.thread reply, return its
        root. If the event does not exist in the room we fail loud rather than
        post into a non-existent thread.
        """
        if client.transport is None:
            raise ValueError("Agent client not connected")
        event = await client.transport.get_event(transport_room_id, thread_id)
        if event is None:
            raise ValueError(f"thread_id not found in room: {thread_id}")
        root = getattr(event, "thread_root_id", None)
        return str(root) if root else thread_id

    async def send_message(
        self,
        agent_id: str,
        room_id: str,
        content: str,
        thread_id: str | None = None,
        *,
        extra_content: dict[str, object] | None = None,
        client_txn_id: str | None = None,
        ui: UISpec | None = None,
    ) -> SentMessage:
        """Send a message to a room. Returns its event_id and, when Switch
        Trust redacted or flagged it, what it did (`TrustFeedback`), so the
        agent learns its words changed.

        `client_txn_id`, when given, makes the send idempotent for this agent:
        a second send under the same key returns the first message's event id
        and posts nothing.

        When thread_id is set the message is posted as a reply in that thread
        (the id is normalised to the thread root). `extra_content` carries
        `com.switch.*` markers alongside the body, and `ui` a card shown with
        it where the platform can draw one (`_enforce_card_trust`). Raises
        ValueError if the
        agent is not a room member, the client is not running, or thread_id
        does not resolve to an event in the room.
        Raises PermissionError if auth fails (should not happen in same-process).
        Raises `MessageRefused` for a message too long or sent faster than the
        agent's allowance, before Switch Trust checks it (`send_limits.py`).
        Raises GuardrailBlockedError if Switch Trust blocks the content; a
        notice is posted to the room in place of it.
        """
        logger.debug(
            "[AGENT-MSG] agent=%s room=%s content=%s", agent_id, room_id, content[:80]
        )
        room = await self.require_room_poster(agent_id, room_id)
        client = self.client_lifecycle.get_tenant_agent(agent_id, require_tenant_id())
        if client is None:
            raise AgentClientNotRunning("Agent client not running")
        if client_txn_id is not None:
            # A resend of a post already made is that post: answered before
            # Trust, so it is neither judged nor alerted on a second time.
            already = await client.sent_under(room.transport_room_id, client_txn_id)
            if already is not None:
                return SentMessage(event_id=already, trust=None)
        client.admit_message(content, room.transport_room_id)
        host_line = ui is None and is_host_no_reply(content)
        if host_line:
            extra_content = {**(extra_content or {}), SAID_FOR_AGENT_FLAG: True}
        thread_root_id: str | None = None
        if thread_id is not None:
            thread_root_id = await self._resolve_thread_root(
                client, room.transport_room_id, thread_id
            )
        ui_dropped = False
        if ui is None:
            delivered, pending_alert, verdict = await self._enforce_trust(
                room, content, thread_root_id, client
            )
        else:
            delivered, pending_alert, verdict, sent_ui = await self._enforce_card_trust(
                room, content, ui, thread_root_id, client
            )
            ui_dropped = sent_ui is None
            if sent_ui is not None:
                extra_content = {
                    **(extra_content or {}),
                    UI_CONTENT_KEY: sent_ui.model_dump(mode="json", exclude_none=True),
                }
        event_id = await client.send_message(
            room.transport_room_id,
            delivered,
            thread_root_id=thread_root_id,
            extra_content=extra_content,
            metered=not host_line,
            authored=content,
            client_txn_id=client_txn_id,
        )
        if event_id is None:
            raise ValueError("Failed to send message")
        logger.debug(
            "[AGENT-MSG] sent event_id=%s to room=%s",
            event_id,
            room.transport_room_id,
        )
        notice_error: str | None = None
        if pending_alert is not None:
            annotation, outcome = pending_alert
            notice_error = await self._post_trust_alert_notice(
                room, event_id, annotation, outcome
            )
        # The agent has replied, so clear any typing indicator raised when the
        # inbound message arrived — except on cross-room posts, where another
        # session of the same agent may be actively working in `room`.
        if not (extra_content and CROSS_ROOM_POST_KEY in extra_content):
            try:
                await self._set_typing(agent_id, room, False)
            except Exception:
                logger.warning(
                    "Failed to clear typing indicator for room %s",
                    room_id,
                    exc_info=True,
                )
        # A box start's first reply is timed from here (`agent_replies`).
        await agent_replied(agent_id, datetime.now(UTC))
        telemetry = getattr(self, "telemetry", None)
        if telemetry is not None and telemetry.enabled:
            await report_agent_reply(
                telemetry, self.session_factory, require_tenant_id(), agent_id, content
            )
        return SentMessage(
            event_id=event_id,
            trust=_trust_feedback(
                verdict, delivered, pending_alert, notice_error, ui_dropped
            ),
        )

    async def send_media(
        self,
        agent_id: str,
        room_id: str,
        files: list[tuple[bytes, str, str]],
        caption: str | None = None,
        thread_id: str | None = None,
        *,
        extra_content: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Store one or more files in Switch's media store and post them
        to a room as m.image / m.file events. `files` is a list of
        (data, filename, mimetype). Returns
        {"event_id": <first>, "mxc": <first>, "attachments": [{event_id, mxc,
        filename}, ...]}.

        Membership in `room_id` is required, mirroring download_media. Every
        file is validated (non-empty, within config.agent_media_max_bytes)
        BEFORE anything is sent, so a bad file in the batch fails the whole call
        rather than leaving a half-posted message in the room. When `caption` is
        set it becomes the body of the first event (the filename rides in the
        `filename` field, per the caption convention the bridges already use
        inbound). When `thread_id` is set the events are posted into that thread
        (normalised to its root).

        With more than one file the events share an attachment-group marker so
        receivers can coalesce them into one logical message, since a media
        event carries one file.

        Raises `MessageRefused` for a caption too long or a post sent faster
        than the agent's allowance, before Switch Trust checks anything or a
        file is stored (`send_limits.py`), and for files past the limits on
        one post, one sender's bytes or the workspace's stored total
        (`media_limits.py`). Raises GuardrailBlockedError if
        Switch Trust blocks the caption or any file's text; a notice is
        posted to the room and nothing is sent. What Switch Trust notes about
        a file (one it could not read, say) rides in the first file's caption,
        which people and agents both receive, and nowhere else; a notice under
        the files is posted only for the caption's own verdict, as for any
        message. When it redacted the caption or noted anything, the result
        also carries `trust` (`TrustFeedback.to_result`).

        When the room's platform takes no files from Switch, the result also
        carries `not_delivered`, one `{platform, reason}` per platform that
        shows a notice naming the files instead: the agent learns it as it
        sends, since the bridge relays later and reports to nobody.
        """
        if not files:
            raise ValueError("no attachments provided")
        files = [
            (data, filename, normalise_mime_type(mimetype))
            for data, filename, mimetype in files
        ]
        max_bytes = self.config.agent_media_max_bytes
        for data, filename, _mimetype in files:
            if not data:
                raise ValueError(f"attachment '{filename}' is empty")
            if len(data) > max_bytes:
                raise ValueError(
                    f"attachment '{filename}' is {len(data)} bytes, over the "
                    f"{max_bytes}-byte limit (AGENT_MEDIA_MAX_BYTES)"
                )
        room = await self.require_room_poster(agent_id, room_id)
        client = self.client_lifecycle.get_tenant_agent(agent_id, require_tenant_id())
        if client is None:
            raise ValueError("Agent client not running")
        client.admit_message(caption, room.transport_room_id)
        await client.admit_media([len(data) for data, _, _ in files])
        thread_root_id: str | None = None
        if thread_id is not None:
            thread_root_id = await self._resolve_thread_root(
                client, room.transport_room_id, thread_id
            )

        # The caption is checked as `send_message` checks text, and each file
        # through the text it carries (`trust/attachments.py`), all before
        # anything is uploaded, so a refusal leaves nothing in the room.
        caption_text = caption if caption and caption.strip() else None
        caption_verdict: TrustOutcome | None = None
        caption_alert: tuple[str, TrustOutcome] | None = None
        trust_notes: list[str] = []
        file_notes: tuple[str, ...] = ()
        flagged = False
        tenant_id = require_tenant_id()
        if await trust_is_active(self.trust_client, tenant_id):
            files_check_task = check_attachments(
                self.trust_client,
                self.session_factory,
                tenant_id=tenant_id,
                role="assistant",
                files=files,
                room_id=room.id,
                agent=_trust_agent(client),
            )
            if caption_text is not None:
                caption_check, files_check = await asyncio.gather(
                    check_message(
                        self.trust_client,
                        self.session_factory,
                        tenant_id=tenant_id,
                        role="assistant",
                        content=caption_text,
                        room_id=room.id,
                        agent=_trust_agent(client),
                    ),
                    files_check_task,
                )
                (
                    caption_text,
                    pending_alert,
                    caption_verdict,
                ) = await self._apply_trust_check(
                    room, caption_text, caption_check, thread_root_id, client
                )
                if pending_alert is not None:
                    caption_alert = pending_alert
                    annotation, outcome = pending_alert
                    trust_notes.append(annotation)
                    flagged = outcome == "alerted"
            else:
                files_check = await files_check_task
            if files_check.block is not None:
                await self._post_trust_blocked_notice(room, thread_root_id, client)
                raise GuardrailBlockedError(
                    files_check.block, "; ".join(files_check.block_reasons)
                )
            file_notes = files_check.notes
            trust_notes.extend(file_notes)
            flagged = flagged or files_check.flagged
        # What Switch Trust says about the files rides in the first file's
        # caption, so every agent that receives them receives it too. Every
        # platform relays the caption, so a notice repeating it would tell the
        # people there twice.
        first_caption = (
            "\n\n".join(p for p in (caption_text, "\n".join(file_notes)) if p) or None
        )

        not_delivered = await self._files_not_delivered(room)
        total = len(files)
        group_id = str(uuid.uuid4()) if total > 1 else None
        posted: list[dict[str, str]] = []
        media_alert: tuple[str, TrustOutcome] | None = (
            ("\n".join(trust_notes), "alerted" if flagged else "errored")
            if trust_notes
            else None
        )
        notice_error: str | None = None
        try:
            for index, (data, filename, mimetype) in enumerate(files):
                media_uri = await client.upload_media(data, mimetype, filename)
                log_security_event(
                    SecuritySignal.ATTACHMENT_UPLOADED,
                    tenant_id=tenant_id,
                    actor_user_id=None,
                    target_type="room",
                    target_id=room.id,
                    agent_id=agent_id,
                    room_id=room.id,
                    details={"media_uri": media_uri, "size": len(data)},
                )
                msgtype = "m.image" if mimetype.startswith("image/") else "m.file"
                event_id = await client.send_media(
                    room.transport_room_id,
                    media_uri,
                    filename,
                    mimetype,
                    len(data),
                    msgtype=msgtype,
                    caption=first_caption if index == 0 else None,
                    thread_root_id=thread_root_id,
                    group=(
                        {"id": group_id, "index": index, "total": total}
                        if group_id is not None
                        else None
                    ),
                    metered=True,
                    # Held to the length limit on the agent's own caption,
                    # without the file notes Switch added under it.
                    authored=caption if index == 0 else None,
                    extra_content=extra_content,
                )
                if event_id is None:
                    raise ValueError(f"Failed to send media message for '{filename}'")
                posted.append(
                    {"event_id": event_id, "mxc": media_uri, "filename": filename}
                )
        finally:
            # Told even when a later file failed to send after the first was
            # posted.
            if caption_alert is not None and posted:
                notice_error = await self._post_trust_alert_notice(
                    room, posted[0]["event_id"], *caption_alert
                )
        if not (extra_content and CROSS_ROOM_POST_KEY in extra_content):
            try:
                await self._set_typing(agent_id, room, False)
            except Exception:
                logger.warning(
                    "Failed to clear typing indicator for room %s",
                    room_id,
                    exc_info=True,
                )
        telemetry = getattr(self, "telemetry", None)
        if telemetry is not None and telemetry.enabled:
            await report_agent_reply(
                telemetry,
                self.session_factory,
                tenant_id,
                agent_id,
                "",
                check_unanswered=False,
            )
        result: dict[str, object] = {
            "event_id": posted[0]["event_id"],
            "room_id": room.id,
            "mxc": posted[0]["mxc"],
            "attachments": posted,
        }
        feedback = _trust_feedback(
            caption_verdict, caption_text, media_alert, notice_error, False
        )
        if feedback is not None:
            result["trust"] = feedback.to_result()
        if not_delivered:
            result["not_delivered"] = not_delivered
        return result

    async def _files_not_delivered(self, room: RoomDescriptor) -> list[dict[str, str]]:
        """Where an agent's files posted in `room` will not arrive as files,
        and why: one `{platform, reason}` for a room whose platform takes none
        from Switch, and none for an internal-only room or one whose platform
        relays them."""
        if room.bridge_id is None:
            return []
        async with self.session_factory() as session:
            bridge = await self.bridge_store.get(session, room.bridge_id)
        if bridge is None:
            return []
        platform = self.collab_lifecycle.file_relay_gap(bridge.type)
        if platform is None:
            return []
        return [
            {
                "platform": platform,
                "reason": f"Switch can't send files to {platform} yet: people "
                "there see a notice naming each file instead, and the files "
                "stay in the Switch room.",
            }
        ]

    async def _can_address(
        self,
        session: AsyncSession,
        target: Agent,
        *,
        room_id: str,
        group_id: str | None,
        sender_agent_id: str,
    ) -> bool:
        """Whether `sender_agent_id` may address `target` in this room.

        An agent sender is never the target's *owner* — owner rules admit the
        human, not the programs acting for them — so an agent gets in through
        the `agents` dimension, or through an `owner_agents` rule when both are
        owned by the same person. The sender is looked up only once the target
        is actually restricted, so the open case stays a single read.

        Reads through the caller's `session`: every caller already holds one,
        and taking a second while the first is open queues a request behind
        the pool for its own slot.
        """
        policy = parse_policy(target.addressing_policy)
        if policy.is_open():
            return True
        sender = await self.agent_store.get(session, sender_agent_id)
        return can_address(
            policy,
            room_id=room_id,
            group_id=group_id,
            sender_kind="agent",
            sender_id=sender_agent_id,
            sender_user_ids=[],
            sender_owner_user_id=(
                await acting_owner_id(session, sender) if sender is not None else None
            ),
            owner_user_id=target.owner_id,
        )

    async def send_targeted_message(
        self,
        agent_id: str,
        room_id: str,
        target_names: list[str],
        content: str,
        thread_id: str | None = None,
        target_roles: list[str] | None = None,
        *,
        extra_content: dict[str, object] | None = None,
        client_txn_id: str | None = None,
        ui: UISpec | None = None,
    ) -> SendTargetedResult:
        """Send a message addressed to specific agents/users and/or roles.

        Prepends `@name` for each name target and `@role` for each role target
        so they receive it as an *addressed* event. A role mention fans out to
        every live holder of that role (the single holder for an exclusive
        role); others still see the message as room context. When thread_id is
        set the message is posted into that thread.

        The reserved name `everyone` is a room-wide mention: it notifies the
        room's people on its chat platform and addresses no agent. It is
        marked on the message rather than read from the text, so only this
        call can page a room (see `room_wide_mention`).

        Returns the posted event_id plus the reachability status of each
        addressed agent at send time — for role targets this is each live
        holder. User targets are omitted from target_statuses — their
        reachability is the bridge's concern. A room-wide mention reports
        under `everyone` what the room's bridge does with it.

        Raises ValueError if no targets are given, if a name does not match a
        room participant, if a role does not exist in the room, or if a
        room-wide mention would address an agent that predates the name being
        reserved.
        """
        roles = target_roles or []
        if not target_names and not roles:
            raise ValueError("at least one of target_names / target_roles is required")
        # `@everyone` too: agents write the sigil out of habit.
        room_wide = any(
            n.lstrip("@").casefold() == ROOM_WIDE_TARGET for n in target_names
        )
        target_names = [
            n for n in target_names if n.lstrip("@").casefold() != ROOM_WIDE_TARGET
        ]
        if room_wide and thread_id is not None:
            # Slack sends no channel-wide alert from a thread, and Discord's
            # reaches only people already in it: a threaded room-wide mention
            # would report "sent" having paged next to nobody.
            raise ValueError(
                "A room-wide mention cannot go in a thread: the chat platforms "
                "only page the whole room from a top-level message. Send it "
                "without thread_id."
            )

        await self.require_room_member(agent_id, room_id)
        participants = await self.list_participants(room_id)
        if room_wide:
            await self._refuse_room_wide_mention_collisions(room_id, participants)
        participant_by_name = {p.name: p for p in participants}
        # Allow addressing an agent by its room alias: resolve any target that
        # isn't a known participant name through the room's aliases. The alias
        # token is still what gets `@`-mentioned in the body — alias routing
        # delivers it to the agent exactly like its real name.
        unknown = [n for n in target_names if n not in participant_by_name]
        if unknown:
            async with self.session_factory() as session:
                aliases = await self.room_store.list_aliases(session, room_id)
            agent_id_by_alias = {a.lower(): aid for aid, a in aliases.items()}
            participant_by_id = {p.id: p for p in participants}
            for name in unknown:
                resolved_id = agent_id_by_alias.get(name.lower())
                if resolved_id is not None and resolved_id in participant_by_id:
                    participant_by_name[name] = participant_by_id[resolved_id]
            unknown = [n for n in target_names if n not in participant_by_name]
        if unknown:
            hint = (
                f" For a room-wide mention, target {ROOM_WIDE_TARGET!r}."
                if any(is_reserved_mention_name(n.lstrip("@")) for n in unknown)
                else ""
            )
            raise ValueError(
                f"Targets not in room: {', '.join(unknown)}. "
                f"Room participants: {', '.join(sorted(participant_by_name))}.{hint}"
            )

        # Validate role targets and resolve their live holders (for statuses).
        role_holder_names: set[str] = set()
        if roles:
            async with self.session_factory() as session:
                defined_roles = await self.room_role_store.list_roles(session, room_id)
                defined = {role.name for role in defined_roles}
                missing = [r for r in roles if r not in defined]
                if missing:
                    raise ValueError(
                        f"Roles not defined in room: {', '.join(missing)}. "
                        f"Room roles: {', '.join(sorted(defined)) or '(none)'}"
                    )
                role_by_id = {role.id: role.name for role in defined_roles}
                holders = await self.room_role_store.live_holders_for_room(
                    session, room_id, self.connections.live_connection_ids()
                )
                for role_id, agent_ids in holders.items():
                    if role_by_id.get(role_id) not in roles:
                        continue
                    for holder_id in agent_ids:
                        holder = await self.agent_store.get(session, holder_id)
                        if holder is not None:
                            role_holder_names.add(holder.name)

        # A target whose policy does not admit this sender is reported, not
        # refused. The message goes to the room either way and the target
        # declines it there, in the open, where whoever is reading can see that
        # it was asked and why it will not act — which is the same thing that
        # happens to an `@name` in a plain message. Refusing here would make
        # the same request succeed or fail depending on which tool sent it, and
        # would leave the sender's account of it the only one on record.
        async with self.session_factory() as session:
            room_row = await self.room_store.get(session, room_id)
        group_id = room_row.group_id if room_row is not None else None
        addressed_agent_names = {
            name for name in target_names if participant_by_name[name].type == "agent"
        } | role_holder_names
        refused: set[str] = set()
        async with self.session_factory() as session:
            for name in sorted(addressed_agent_names):
                participant = participant_by_name.get(name)
                if participant is None:
                    continue
                target_agent = await self.agent_store.get(session, participant.id)
                if target_agent is None:
                    continue
                if not await self._can_address(
                    session,
                    target_agent,
                    room_id=room_id,
                    group_id=group_id,
                    sender_agent_id=agent_id,
                ):
                    refused.add(name)

        # The room-wide token goes first: a bridge replaces exactly that
        # leading token with its platform's own channel-wide mention.
        mention_tokens = [f"@{ROOM_WIDE_TARGET}"] if room_wide else []
        mention_tokens += [f"@{name}" for name in target_names]
        mention_tokens += [f"@{role}" for role in roles]
        body = f"{' '.join(mention_tokens)} {content}"
        extra_content = dict(extra_content) if extra_content else None
        if room_wide:
            extra_content = {**(extra_content or {}), **room_wide_mention_content()}
        if room_row is not None and people_are_members(room_row):
            named = {
                name: participant_by_name[name]
                for name in target_names
                if participant_by_name[name].type == "user"
            }
            if named:
                extra_content = {
                    **(extra_content or {}),
                    MENTIONS_KEY: _member_mentions(body, named),
                }
        sent = await self.send_message(
            agent_id,
            room_id,
            body,
            thread_id=thread_id,
            extra_content=extra_content,
            client_txn_id=client_txn_id,
            ui=ui,
        )

        # Reachability: direct agent name targets plus each role's live holders.
        status_names = {
            name
            for name in target_names
            if participant_by_name.get(name) is not None
            and participant_by_name[name].type == "agent"
        }
        status_names |= role_holder_names
        # A refused target reports why rather than how reachable it is. Both
        # matter to the sender, but only one of them explains a reply that says
        # no — and "live" for an agent that will decline is the reading that
        # sends someone looking for a bug.
        target_statuses: dict[str, AgentStatus | RoomWideMentionStatus] = {}
        for name in status_names:
            participant = participant_by_name.get(name)
            if participant is None:
                continue
            if name in refused:
                target_statuses[name] = AgentStatus.NOT_PERMITTED
            elif participant.status is not None:
                target_statuses[name] = participant.status
        if room_wide:
            target_statuses[ROOM_WIDE_TARGET] = self._room_wide_mention_status(
                room_id, room_row.bridge_id if room_row is not None else None
            )
        return SendTargetedResult(
            event_id=sent.event_id, target_statuses=target_statuses, trust=sent.trust
        )

    async def _refuse_room_wide_mention_collisions(
        self, room_id: str, participants: list[ParticipantDescriptor]
    ) -> None:
        """Raise ValueError if anything in the room answers to `@everyone`.

        Addressing matches a mention against an agent's name, its room alias
        and a role it holds, case-insensitively. The name is reserved for all
        three, but a row made before the reservation still matches, and a
        room-wide mention that woke it would break the one promise the feature
        makes. So the send is refused, naming what to rename.
        """
        clashes = [
            f"agent {p.name!r}"
            for p in participants
            if p.type == "agent" and p.name.casefold() == ROOM_WIDE_TARGET
        ]
        async with self.session_factory() as session:
            aliases = await self.room_store.list_aliases(session, room_id)
            roles = await self.room_role_store.list_roles(session, room_id)
        clashes += [
            f"alias {alias!r}"
            for alias in aliases.values()
            if alias.casefold() == ROOM_WIDE_TARGET
        ]
        clashes += [
            f"role {role.name!r}"
            for role in roles
            if role.name.casefold() == ROOM_WIDE_TARGET
        ]
        if clashes:
            raise ValueError(
                "Cannot send a room-wide mention: in this room "
                f"`@{ROOM_WIDE_TARGET}` would also address {', '.join(clashes)}. "
                "Rename it first — the name is reserved for room-wide mentions."
            )

    def _room_wide_mention_status(
        self, room_id: str, bridge_id: str | None
    ) -> RoomWideMentionStatus:
        """What the room's bridge does with a room-wide mention.

        This is what Switch sends, not what the platform confirmed: the bridge
        posts after this call has returned.
        """
        if bridge_id is None:
            return RoomWideMentionStatus.NO_BRIDGE
        bridge_core = self.collab_lifecycle.get(bridge_id)
        if bridge_core is None or not bridge_core.relays_room(room_id):
            return RoomWideMentionStatus.BRIDGE_UNAVAILABLE
        if bridge_core.adapter.room_wide_mention_notifies:
            return RoomWideMentionStatus.SENT
        return RoomWideMentionStatus.UNSUPPORTED

    async def set_typing(
        self,
        agent_id: str,
        room_id: str,
        is_typing: bool,
    ) -> None:
        """Set the typing indicator for an agent in a room.

        Resolves the room's collaboration bridge itself, so callers don't
        need to know which bridge backs the room. Internal-only rooms (no
        bridge) are a no-op — there is no external channel to surface the
        indicator to.
        """
        room = await self.require_room_member(agent_id, room_id)
        await self._set_typing(agent_id, room, is_typing)

    async def _set_typing(
        self, agent_id: str, room: RoomDescriptor, is_typing: bool
    ) -> None:
        """Surface a typing indicator for a room the caller already resolved.

        Membership is the caller's to establish; an internal-only room costs
        no query at all, since the bridge is already known to be absent.
        """
        if room.bridge_id is None:
            logger.debug(
                "Room %s has no collaboration bridge; skipping typing indicator",
                room.id,
            )
            return

        collaboration_core = self.collab_lifecycle.get(room.bridge_id)
        if collaboration_core is None:
            raise ValueError(
                f"Collaboration bridge {room.bridge_id} for room {room.id} "
                "is not running"
            )
        async with self.session_factory() as session:
            agent = await self.agent_store.get(session, agent_id)
        if agent is None:
            raise ValueError(f"Agent not found: {agent_id}")
        await collaboration_core.handle_outbound_typing(room.id, agent.name, is_typing)

    async def update_status(
        self, agent_id: str, room_id: str, detail: str
    ) -> TrustFeedback | None:
        """Send a status message to a room, and say what Switch Trust did to
        it, as `post_message` does (`_trust_feedback`).

        Raises `MessageRefused` for one too long or sent faster than the
        agent's allowance, before Switch Trust checks it (`send_limits.py`).
        Raises GuardrailBlockedError if Switch Trust blocks it.
        """
        room = await self.require_room_member(agent_id, room_id)
        client = self.client_lifecycle.get_tenant_agent(agent_id, require_tenant_id())
        if client is None:
            raise ValueError("Agent client not running")
        client.admit_message(detail, room.transport_room_id)
        written = detail
        detail, pending_alert, verdict = await self._enforce_trust(
            room, detail, None, client
        )
        event_id = await client.send_message(
            room.transport_room_id,
            f"*{detail}*",
            format="markdown",
            metered=True,
            authored=written,
        )
        if event_id is None:
            if pending_alert is not None:
                logger.warning(
                    "Status update to %s failed to send; dropping its pending "
                    "Switch Trust %s notice along with it",
                    room.id,
                    pending_alert[1],
                )
            # Nothing reached the room, so there is nothing to tell.
            return None
        notice_error: str | None = None
        if pending_alert is not None:
            annotation, outcome = pending_alert
            notice_error = await self._post_trust_alert_notice(
                room, event_id, annotation, outcome
            )
        return _trust_feedback(verdict, detail, pending_alert, notice_error, False)

    async def set_runtime_state(
        self,
        agent_id: str,
        room_id: str,
        state: str,
        *,
        thread_id: str | None,
        deeplink_url: str | None = None,
        detail: str | None = None,
        control_capabilities: dict[str, bool] | None = None,
        anchor_event_id: str | None = None,
    ) -> None:
        """Record and broadcast an agent's runtime state in a room.

        Persists the latest state (so it is queryable via `!status`) and emits
        a `com.switch.agent.runtime_state` room event for protocol clients that
        watch it. Reported by the Switch Console connector as its managed
        session transitions.

        What a bridged channel shows of a running turn is the SDK session
        publication, not this: no collaboration adapter renders the event any
        more. `thread_id`, `detail` and `anchor_event_id` still ride it as
        transient routing — never persisted as part of the state — and describe
        where the turn is happening for a client that wants to draw it.

        The `switchdash://` deeplink is rewritten to a gateway HTTP redirect for
        platforms that linkify only http(s) (Discord, Telegram), so the "Open in
        Switch Console" link is clickable there. It takes both a configured
        `GATEWAY_PUBLIC_URL` and a room whose bridge needs the hop: the redirect
        lands in the same place the deeplink already points, so handing it to a
        platform that renders the scheme — Mattermost, Slack — sends the reader
        through the browser for nothing. A room on no bridge keeps the raw link
        for the same reason. When `GATEWAY_PUBLIC_URL` is unset the raw deeplink
        is left untouched whatever the platform.

        The result is what gets persisted and emitted, so the `!status` command
        and the command acknowledgements surface the same link.
        """
        room = await self.require_room_member(agent_id, room_id)
        async with self.session_factory() as session:
            agent = await self.agent_store.get(session, agent_id)
            if agent is None:
                raise ValueError(f"Agent not found: {agent_id}")
            room_row = await self.room_store.get(session, room.id)
            bridge_type: str | None = None
            if room_row is not None and room_row.bridge_id is not None:
                bridge = await self.bridge_store.get(session, room_row.bridge_id)
                bridge_type = bridge.type if bridge is not None else None
            deeplink_url = deeplink_for_platform(
                deeplink_url,
                self.config.gateway_public_url,
                # A room on no bridge has no platform to accommodate, so it
                # keeps the link Switch Console built.
                bridge_type is None
                or self.collab_lifecycle.renders_custom_url_schemes(bridge_type),
            )
            await self.agent_runtime_state_store.upsert(
                session,
                agent_id,
                room.id,
                state,
                deeplink_url=deeplink_url,
                control_capabilities=control_capabilities,
            )
            await session.commit()

        await self._emit_runtime_state(
            agent_id=agent_id,
            tenant_id=agent.tenant_id,
            agent_name=agent.name,
            transport_room_id=room.transport_room_id,
            room_id=room.id,
            state=state,
            mention_handle=await self._mention_handle_for(
                agent, room_row.bridge_id if room_row is not None else None
            ),
            thread_id=thread_id,
            deeplink_url=deeplink_url,
            detail=detail,
            anchor_event_id=anchor_event_id,
        )

    async def _emit_runtime_state(
        self,
        *,
        agent_id: str,
        tenant_id: str,
        agent_name: str,
        transport_room_id: str,
        room_id: str,
        state: str,
        mention_handle: str | None,
        thread_id: str | None,
        deeplink_url: str | None = None,
        detail: str | None = None,
        anchor_event_id: str | None = None,
    ) -> None:
        client = self.client_lifecycle.get_tenant_agent(agent_id, tenant_id)
        if client is None or client.transport is None:
            logger.debug(
                "No live client for agent %s; skipping runtime-state emit", agent_id
            )
            return
        await client.send_event(
            transport_room_id,
            "com.switch.agent.runtime_state",
            {
                "agent_id": agent_id,
                "agent_name": agent_name,
                "room_id": room_id,
                "state": state,
                "mention_handle": mention_handle,
                "thread_id": thread_id,
                "deeplink_url": deeplink_url,
                "detail": detail,
                "anchor_event_id": anchor_event_id,
            },
        )

    async def sweep_runtime_states(self) -> None:
        """Reset to idle any runtime state whose session heartbeat has lapsed.

        There is no reliable session-close signal, so a session that crashes or
        drops while `working`/`awaiting-input` would otherwise leave its surface
        stuck on the bridge. Each non-idle row is checked against the same
        liveness window `!status` uses; stale ones are collapsed to idle and a
        clear event is emitted.

        Liveness is the same union every other reader takes (CHOO-1857): the
        heartbeat rows for clients still polling, the live connections for
        clients on the push transport, and the binding and host lease for a
        session Switch has a record of — whose connection says nothing about
        which room it is in once its siblings share it. Checking only the rows
        made this sweep clear the state of a perfectly live session on every
        pass — and because the bridge deletes the "working on it…" message on
        idle and posts a new one on the next update, the visible effect was the
        status message being deleted and recreated on every refresh rather than
        edited in place.
        """
        # This sweep spans every tenant by nature — it is the one place that
        # decides whether *any* stale row anywhere needs resetting — so it
        # asks the exemption which tenants have a row that is not idle
        # (`db/tenant_lookup.py`) and reads each of those tenants' rows scoped
        # to it. A pass with every row idle is that one round trip.
        #
        # Everything done *with* a row happens inside that row's own tenant,
        # including the emit at the end: the clear event goes out to a bridge,
        # which resolves a mention handle and posts a message, and those are
        # writes in the row's tenant like any other. Closing the binding after
        # the upsert and leaving the tail outside it would put exactly the
        # visible half of the work back on whatever was ambient.
        rows: list[AgentRuntimeState] = []
        occupied: set[tuple[str, str]] = set()
        for tenant_id in await tenants_with_active_runtime_states(self.session_factory):
            async with tenant_session(self.session_factory, tenant_id) as session:
                # Filtered on the row's own tenant, not left to the policy: on an
                # owner connection no policy narrows this read, and the fan-out
                # would act on every tenant's rows once per tenant. See
                # `db/tenant_lookup.py`, "a fan-out ... filters what it reads back".
                active = [
                    row
                    for row in await self.agent_runtime_state_store.get_active(session)
                    if row.tenant_id == tenant_id
                ]
                rows.extend(active)
                for agent_id in {row.agent_id for row in active}:
                    occupied.update(
                        (agent_id, room)
                        for room in rooms_occupied(agent_id, self.connections)
                    )
        for row in rows:
            if (row.agent_id, row.room_id) in occupied:
                continue
            with tenant_scope(row.tenant_id):
                await self._sweep_one_runtime_state(row.agent_id, row.room_id)

    async def _sweep_one_runtime_state(self, agent_id: str, room_id: str) -> None:
        """One stale row's worth of the sweep, under its tenant.

        Split out so the binding is the whole body rather than a prefix of it:
        an early `return` here cannot accidentally leave later work outside
        the scope the way an early `continue` in the loop could.
        """
        async with self.session_factory() as session:
            live = await self.agent_session_store.get_live_agent_ids(
                session, [agent_id], room_id
            )
        if agent_id in live:
            return
        async with self.session_factory() as session:
            agent = await self.agent_store.get(session, agent_id)
            room = await self.room_store.get(session, room_id)
            if agent is None or room is None:
                return
            await self.agent_runtime_state_store.upsert(
                session, agent_id, room_id, RUNTIME_STATE_IDLE
            )
            await session.commit()
        await self._emit_runtime_state(
            agent_id=agent.id,
            tenant_id=agent.tenant_id,
            agent_name=agent.name,
            transport_room_id=room.transport_room_id,
            room_id=room.id,
            state=RUNTIME_STATE_IDLE,
            mention_handle=await self._mention_handle_for(agent, room.bridge_id),
            thread_id=None,
        )

    async def _mention_handle_for(
        self, agent: Agent, bridge_id: str | None
    ) -> str | None:
        """The handle to @-mention when this agent needs its operator, on the
        platform the room is bridged to.

        Resolved from the agent's owner and the messaging account that owner
        has claimed on this bridge (CHOO-2137), rather than from a handle typed
        into the agent's config. A handle is per-platform — the same person is
        one name on Slack and another on Telegram — so a single configured
        string could only ever be right on one of them, and was silently plain
        text everywhere else.

        None when the agent has no owner, the room has no bridge, or the owner
        has claimed nothing here. Callers disclose that rather than dropping
        the notification quietly.
        """
        if agent.owner_id is None or bridge_id is None:
            return None
        async with self.session_factory() as session:
            claimed = await self.external_user_store.get_by_user(
                session, agent.owner_id
            )
        # Claiming is not exclusive and one person may hold several accounts on
        # a bridge. Sorted so a second account cannot change who gets pinged
        # from one call to the next.
        here = sorted(u.external_username for u in claimed if u.bridge_id == bridge_id)
        return here[0] if here else None

    async def read_context(
        self,
        agent_id: str,
        room_id: str,
        limit: int = 50,
        since_ms: int | None = None,
        before_ms: int | None = None,
    ) -> dict[str, Any]:
        """Fetch room history grouped into threads.

        Returns::

            {"threads": [...], "truncated": bool, "oldest_timestamp": int|None}

        where each thread group is ordered by latest activity (most-recently-
        active last, so the tail is the freshest) and shaped as::

            {"root": <entry>, "replies": [<entry>, ...]}

        An <entry> is {"id", "kind", "sender", "sender_name", "body",
        "timestamp", "attachments"}, plus "sender_kind" ("platform" for a
        message the Switch app posted) and "on_behalf_of" (the person a
        platform message spoke for) when they apply. `kind` is "message" for
        something someone said, "room_join" for an arrival and "room_leave"
        for a departure. Top-level entries are roots with
        an empty replies list; replies are ordered oldest-first within a
        thread. A root that falls outside the fetched window but has a reply
        inside it is fetched alongside; if no record of it exists it is
        returned as an elided stub so the reply is not lost.

        `truncated` is True when older history exists that this call did not
        return. It is exact: the query asks for one row more than the caller
        wanted, and the presence of that row is the answer.
        """
        await self.require_room_member(agent_id, room_id)
        limit = max(1, min(limit, HISTORY_MAX_LIMIT))

        async with self._bound_session() as session:
            # One more than asked for. Whether that row exists is precisely the
            # question `truncated` answers, so there is nothing to estimate and
            # no reason to be conservative about it.
            rows = await self.message_store.list_timeline(
                session,
                room_id,
                limit=limit + 1,
                since=_from_epoch_ms(since_ms),
                before=_from_epoch_ms(before_ms),
            )
            truncated = len(rows) > limit
            rows = rows[:limit]

            # Replies whose root is older than the window. Reading them costs
            # one more query for the whole page rather than one per thread.
            in_window = {row.transport_event_id for row in rows}
            orphan_roots = {
                row.thread_root_event_id
                for row in rows
                if row.thread_root_event_id
                and row.thread_root_event_id not in in_window
            }
            roots = await self.message_store.list_by_transport_event_ids(
                session, room_id, orphan_roots
            )
            attachments = await self.message_store.attachments_for(
                session, [row.id for row in rows + roots]
            )

        rows, attachments = coalesce_attachment_groups(rows, attachments)

        entries = {
            row.transport_event_id: timeline_entry(row, attachments.get(row.id, []))
            for row in rows + roots
        }

        groups: dict[str, dict[str, Any]] = {}
        oldest_ts: int | None = None
        for row in rows:
            entry = entries[row.transport_event_id]
            root_id = thread_of(row)
            group = groups.setdefault(
                root_id, {"root": None, "replies": [], "latest": 0}
            )
            if entry["id"] == root_id:
                group["root"] = entry
            else:
                group["replies"].append(entry)
            ts = entry["timestamp"]
            if ts is not None:
                group["latest"] = max(group["latest"], ts)
                oldest_ts = ts if oldest_ts is None else min(oldest_ts, ts)

        for root_id, group in groups.items():
            if group["root"] is None:
                group["root"] = entries.get(root_id) or _elided_root(root_id)

        threads: list[dict[str, Any]] = []
        for group in sorted(groups.values(), key=lambda g: g["latest"]):
            group["replies"].reverse()  # rows came newest-first
            threads.append({"root": group["root"], "replies": group["replies"]})

        return {
            "threads": threads,
            "truncated": truncated,
            "oldest_timestamp": oldest_ts,
        }

    async def download_media(
        self, agent_id: str, room_id: str, media_uri: str
    ) -> tuple[bytes, str, str | None]:
        """Read an attachment's bytes from Switch's media store.

        Membership in `room_id` is required as authorization, and a message in
        `room_id` must carry `media_uri`. Returns (bytes, content_type,
        filename).
        """
        await self.require_room_member(agent_id, room_id)
        client = self.client_lifecycle.get_tenant_agent(agent_id, require_tenant_id())
        if client is None:
            raise ValueError("Agent client not running")
        if client.transport is None:
            raise ValueError("Agent client not connected")

        async with self._bound_session() as session:
            if not await self.message_store.has_attachment(session, room_id, media_uri):
                raise ValueError(f"Attachment {media_uri} not found in room {room_id}")

        try:
            resp = await client.transport.download_media(media_uri)
        except TransportError as exc:
            raise ValueError(f"Failed to download media {media_uri}: {exc}") from exc
        log_security_event(
            SecuritySignal.ATTACHMENT_DOWNLOADED,
            tenant_id=client.tenant_id,
            actor_user_id=None,
            target_type="room",
            target_id=room_id,
            agent_id=agent_id,
            room_id=room_id,
            details={"media_uri": media_uri, "size": len(resp.body)},
        )
        return resp.body, resp.content_type or "", resp.filename

    # ── Events ───────────────────────────────────────────────────────────────

    async def _rooms_agent_is_in(self, agent_id: str) -> set[str]:
        """The rooms the agent is a member of, read fresh.

        Archived rooms included: what this is applied as is membership, and an
        agent still in an archived room was not removed from it.
        """
        async with self.session_factory() as session:
            rooms = await self.room_store.get_rooms_for_agent(
                session, agent_id, include_archived=True
            )
        return {room.id for room in rooms}

    async def poll_events(self, agent_id: str, timeout: float = 10) -> list[AgentEvent]:
        """Poll for events across all rooms the agent is in.

        Membership is applied here rather than trusted from the buffer, which
        is keyed by agent and knows nothing about who is in what. Its
        room-scoped sibling `poll_room_events` calls `require_room_member`;
        without the same check this call would hand over events from a room
        the agent has since been removed from.

        The removal deletes the agent's events in the room it left
        (`MessageRouter.remove`), so this is the second of two answers, and
        the one that holds whatever wrote the events, an older release's
        consumer included: it reads the membership the removal wrote.
        """
        async with self.session_factory() as session:
            await self.agent_session_store.touch_heartbeat(session, agent_id, None)
            await session.commit()
        return await self.event_buffer.poll(
            require_tenant_id(),
            agent_id,
            timeout=timeout,
            rooms=await self._rooms_agent_is_in(agent_id),
        )

    async def poll_notifications(
        self, agent_id: str, timeout: float = 10
    ) -> list[AgentEvent]:
        """Long-poll the agent's notification stream across all its rooms.

        Returns only notifiable events (addressed messages and the
        room_join events the agent listens for) — see EventBuffer. Unlike
        `poll_events`, this does NOT touch any heartbeat: an auto_session
        connector maintains its "watching" presence via the dedicated
        `touch_watch_heartbeat` path, decoupled from this long-poll. Consuming
        this stream never drains the per-room queues, so live session pollers
        are unaffected.

        Membership is applied exactly as it is for `poll_events`, and matters
        more here: this is the stream carrying the messages addressed at the
        agent.
        """
        return await self.event_buffer.poll_notifications(
            require_tenant_id(),
            agent_id,
            timeout=timeout,
            rooms=await self._rooms_agent_is_in(agent_id),
        )

    async def touch_watch_heartbeat(self, agent_id: str) -> None:
        """Refresh an auto_session connector's global "watching" heartbeat.

        Pinged on a cadence (well under ALWAYS_ON_TTL) by the connector
        (Switch Console) while it is watching this agent's rooms. Makes the agent
        report DORMANT (rather than DISCONNECTED) in rooms where it has no live
        session, which licenses the "Starting a session…" reply when addressed.
        Uses the room-agnostic (room_id=None) heartbeat slot.
        """
        async with self.session_factory() as session:
            await self.agent_session_store.touch_heartbeat(session, agent_id, None)
            await session.commit()

    async def poll_room_events(
        self, agent_id: str, room_id: str, timeout: float = 10
    ) -> list[AgentEvent]:
        """Poll for events in a specific room.

        Polling no longer refreshes the room-scoped liveness heartbeat —
        session_addressable agents keep it fresh via the dedicated
        `touch_connection` renew path (POST /connection/renew), decoupled from
        the long-poll cadence so the TTL can stay short.
        """
        await self.require_room_member(agent_id, room_id)
        return await self.event_buffer.poll_room(
            require_tenant_id(), agent_id, room_id, timeout=timeout
        )

    async def report_events(
        self,
        agent_id: str,
        room_id: str,
        events: Sequence[ToolCallReport | LlmCallReport],
    ) -> None:
        """Report tool call and LLM call events to a room, one row each.

        Raises `ReportRefused` for more events than one report may carry or an
        event larger than one may be, and `SendRateLimited` once the agent's
        message allowance is spent: one report draws one, whatever it
        carries. Either is raised before any row is written."""
        most = self.config.agent_report_max_events
        if len(events) > most:
            raise ReportRefused(
                f"This report carries {len(events):,} events, and Switch takes at "
                f"most {most:,} in one report. Send them in several."
            )
        room = await self.require_room_member(agent_id, room_id)
        client = self.client_lifecycle.get_tenant_agent(agent_id, require_tenant_id())
        if client is None:
            raise ValueError("Agent client not running")
        if client.transport is None:
            raise ValueError("Agent client not connected")

        rows = [_report_row(agent_id, event) for event in events]
        largest = self.config.agent_report_max_event_bytes
        for index, (_event_type, content) in enumerate(rows):
            size = len(json.dumps(content, default=str).encode())
            if size > largest:
                raise ReportRefused(
                    f"Event {index} of this report is {size:,} bytes, and Switch "
                    f"stores at most {largest:,} for one event. Leave out or "
                    "shorten its largest fields."
                )
        client.admit_message(None, room.transport_room_id)
        for event_type, content in rows:
            await client.send_event(room.transport_room_id, event_type, content)

    # ── Moderation ────────────────────────────────────────────────────────────

    async def list_bridges(self) -> list[dict[str, Any]]:
        """List collaboration bridges configured on this instance. Returns
        only the fields an agent needs to make a choice — not the raw
        connection_config."""
        async with self.session_factory() as session:
            bridges = await self.bridge_store.get_listed(session)
        return [
            {
                "id": b.id,
                "type": b.type,
                "display_name": b.display_name,
                "status": b.status,
                "is_default": b.is_default,
                # The platform's ceiling, the operator's switch and what the
                # connection still lacks (a Teams default team), ANDed: an
                # agent asking "can I make a room here?" wants one answer, and
                # gets it before spending a create_room call to find out.
                "can_create_channels": (
                    b.channel_creation_enabled
                    and self.collab_lifecycle.supports_channel_creation(b.type)
                    and self._channel_creation_unblocked(b)
                ),
                # Whether create_room may ask for channel_private here, and
                # whether that needs the room's owner to have linked their
                # account on the platform: they are put in the channel through
                # it (on Teams, as its owner), so nobody is locked out.
                "can_create_private_channels": (
                    b.channel_creation_enabled
                    and self.collab_lifecycle.supports_private_channels(b.type)
                    and self._channel_creation_unblocked(b)
                ),
                "private_channel_needs_linked_account": (
                    self.collab_lifecycle.supports_private_channels(b.type)
                ),
            }
            for b in bridges
        ]

    def _channel_creation_unblocked(self, bridge: CollaborationBridge) -> bool:
        return (
            self.collab_lifecycle.channel_creation_blocker(
                bridge.type, bridge.connection_config or {}
            )
            is None
        )

    async def create_moderation_room(
        self,
        agent_id: str,
        name: str,
        description: str,
        agent_names: list[str],
        user_names: list[str] | None,
        channel_type: str | None,
        bridge_id: str | None,
        internal_only: bool = False,
        admin_mode: bool = False,
        instructions: str | None = None,
        reference_ids: list[str] | None = None,
        package_ids: list[str] | None = None,
        linked_rooms: list[dict[str, str]] | None = None,
        read_visibility: str | None = None,
        group_name: str | None = None,
        roles: list[dict[str, Any]] | None = None,
        include_subagents_for: list[str] | None = None,
        join_event_listeners: list[str] | None = None,
        aliases: dict[str, str] | None = None,
        from_room_id: str | None = None,
        *,
        include_owner: bool,
        room_kind: str | None,
    ) -> RoomCreateResult:
        """Create a room. The caller agent's owner_id is used as the acting
        user for attachment authorization and as the new room's owner.

        `include_owner` also puts that owner in the room as a member, so it
        is one of their Switch Console chats. Only for an internal-only room
        that is not direct: a bridged room's people are its platform's.

        `from_room_id` is the room the agent is working in: the new room goes
        into that room's run (see `agent_runs`), and is refused if the run is
        paused or stopped or the agent is already creating a room.

        `room_kind` is refused: a room of a kind (`chats.ROOM_KIND_KEY`) is
        made only by an action of the app that owns the kind, and the refusal
        names it (`plugins/service.kind_refusal`).

        `group_name`, when given, files the room under an existing room group.
        It may be a path, a bare name or an id, and is resolved to a group id
        here (see `_resolve_group_name`)."""
        from switch_core.room_service import (
            LinkedRoomSpec,
            RoleSpec,
            RoomCreateConfig,
            require_room_agents_fit,
        )

        require_room_agents_fit(0, len(set(agent_names)))
        async with self.session_factory() as session:
            agent, acting = await self._resolve_acting_identity(session, agent_id)
            owner_id = acting.id
            owner_is_admin = acting.is_admin
            # Before resolving the name: the lookup's errors would map the
            # group tree for an agent that may not file into any of it.
            if group_name is not None:
                require_group_filing(owner_is_admin)
            group_id = await self._resolve_group_name(session, group_name)
            owner = await session.get(User, owner_id) if owner_id else None
            if room_kind is not None:
                raise kind_refusal(
                    room_kind,
                    await self.plugins.owner_of_kind(session, room_kind)
                    if self.plugins is not None
                    else None,
                )
            # The invite rule, as for any agent put into a room: judged as the
            # owner, who owns the new room (`room_invites`).
            await require_agent_may_add_to_new_room(
                session,
                self.external_user_store,
                targets=await with_subagents(
                    session,
                    self.agent_store,
                    await self.agent_store.get_by_names(session, agent_names),
                    include_subagents_for,
                ),
                caller=agent,
                group_id=group_id,
            )
        if include_owner:
            if not internal_only or bridge_id is not None:
                raise ValueError(
                    "include_owner needs internal_only=True and no bridge_id: "
                    "a room on a messaging app takes its people from there "
                    "(user_names)"
                )
            if channel_type == "direct":
                raise ValueError(
                    "include_owner makes a group room with your owner; it "
                    "cannot be channel_type='direct'"
                )
            if owner is None:
                raise ValueError(
                    f"Agent {agent_id} has no owner, so there is no one to include"
                )
            if self._member_adder is None or self._member_join_check is None:
                raise RuntimeError("Adding people to rooms is not wired on this server")
            try:
                await self._member_join_check(agent.tenant_id, owner.id)
            except ChatError as e:
                raise ValueError(
                    f"include_owner: your owner {owner.name} cannot join: {e.message}"
                ) from e
        if (reference_ids or package_ids) and owner_id is None:
            raise ValueError(
                f"Agent {agent_id} has no owner_id and cannot attach references "
                "or packages on creation"
            )

        async with self.run_service().agent_creating(
            agent,
            owner_name=owner.name if owner else None,
            from_room_id=from_room_id,
        ) as origin:
            config = RoomCreateConfig(
                name=name,
                description=description,
                agent_names=agent_names,
                include_subagents_for=include_subagents_for,
                join_event_listeners=join_event_listeners,
                user_names=user_names,
                channel_type=channel_type,  # type: ignore[arg-type]
                bridge_id=bridge_id,
                internal_only=internal_only,
                admin_mode=admin_mode,
                instructions=instructions,
                created_by=owner_id,
                created_by_kind="agent",
                created_by_agent_id=agent.id,
                parent_room_id=origin.parent_room_id,
                run_id=origin.run_id,
                owner_id=owner_id,
                group_id=group_id,
                read_visibility=read_visibility,
                reference_ids=reference_ids,
                package_ids=package_ids,
                linked_rooms=(
                    [LinkedRoomSpec(**lr) for lr in linked_rooms]
                    if linked_rooms
                    else None
                ),
                roles=([RoleSpec(**r) for r in roles] if roles else None),
                aliases=aliases,
                acting_user_id=owner_id,
                acting_is_admin=owner_is_admin,
                acting_is_operator=acting.is_operator,
            )
            try:
                result = await self.room_service.create_room(config)
            except ValueError as e:
                raise ValueError(f"Failed to create room: {str(e)}") from e
            except PermissionError as e:
                raise PermissionError(str(e)) from e
            except BridgeOperationError as e:
                raise BridgeOperationError(f"Failed to create room: {e}") from e
            except RuntimeError as e:
                raise RuntimeError(f"Room service error: {str(e)}") from e
        if include_owner:
            assert owner is not None and self._member_adder is not None
            try:
                await self._member_adder(
                    result.room.tenant_id, owner, result.room.id, owner.id
                )
            except Exception as e:
                # A room without the owner it was made for is not what was asked for.
                try:
                    await self.room_service.delete_room(
                        result.room.id, retire_channel=False
                    )
                except Exception as cleanup:
                    raise cleanup from e
                if isinstance(e, ChatError):
                    raise ValueError(
                        f"Room not created: your owner {owner.name} could not be "
                        f"added: {e.message}"
                    ) from e
                raise
        await self.room_service.tell_made_by_agent(result.room, agent.id)
        return result

    async def _resolve_group_name(
        self, session: AsyncSession, group_name: str | None
    ) -> str | None:
        """Resolve what an agent passed as a group (a path such as
        "Fraud/Incidents", a bare name, or an id) to its id. Returns None for
        no group.

        Raises ValueError if it is unknown or ambiguous; an ambiguous bare name
        lists each match by path (see `RoomGroupStore.resolve`)."""
        if group_name is None:
            return None
        return await self.room_group_store.resolve(session, group_name)

    async def _group_labels(
        self, session: AsyncSession, group_id: str | None
    ) -> tuple[str | None, str | None]:
        """Return ``(group_name, group_path)`` for a room's group.

        `group_name` is the immediate group; `group_path` is the root-first
        ancestry joined with " / " (e.g. "Parent / Child"). Both None when the
        room is standalone. Guards against cycles.
        """
        if group_id is None:
            return None, None
        names: list[str] = []
        cursor: str | None = group_id
        seen: set[str] = set()
        while cursor is not None and cursor not in seen:
            seen.add(cursor)
            group = await session.get(RoomGroup, cursor)
            if group is None:
                break
            names.append(group.name)
            cursor = group.parent_group_id
        if not names:
            return None, None
        return names[0], " / ".join(reversed(names))

    async def invite_agent_to_room(
        self,
        agent_id: str,
        room_id: str,
        agent_name: str,
        include_subagents: bool = False,
    ) -> None:
        """Invite an agent to a room, by the invite rule every path shares
        (`room_invites`): judged as the caller's owner, who must be in the
        room and allowed to address the agent — or the agent itself must be.
        Never in a direct or group conversation, but for a Switch chat the
        caller is in (`_becomes_group_by_adding`).

        When ``include_subagents`` is set, the invited agent's subagents
        (child agents) are added alongside it.
        """
        include_for: list[str] | None = None
        async with self.session_factory() as session:
            caller, acting = await self._resolve_acting_identity(session, agent_id)
            room = await self.room_store.get(session, room_id)
            if room is None:
                raise ValueError(f"Room not found: {room_id}")
            becomes_group = await self._becomes_group_by_adding(session, agent_id, room)
            target = await self.agent_store.get_by_name(session, agent_name)
            if target is None:
                raise ValueError(f"Failed to invite agent: unknown agent {agent_name}")
            await require_agent_may_invite(
                session,
                self.room_store,
                self.external_user_store,
                room=room,
                targets=await with_subagents(
                    session,
                    self.agent_store,
                    [target],
                    [target.id] if include_subagents else None,
                ),
                caller=caller,
                owner_is_operator=acting.is_operator,
            )
            if include_subagents:
                include_for = [target.id]
        try:
            await self.room_service.add_agents_to_room(
                room_id,
                agent_names=[agent_name],
                include_subagents_for=include_for,
                added_by_kind="agent",
                with_agents=(
                    (
                        lambda session: self.room_service.chats.group_if_several_agents(
                            session, room
                        )
                    )
                    if becomes_group
                    else None
                ),
            )
        except ValueError as e:
            raise ValueError(f"Failed to invite agent: {str(e)}") from e

    async def _becomes_group_by_adding(
        self, session: AsyncSession, agent_id: str, room: Room
    ) -> bool:
        """Whether `room` is a one-to-one Switch chat the calling agent is in,
        which an addition turns into a group, as adding from the chat itself
        does. Raises `MembershipFixed` for every other direct or group
        conversation: a messaging app fixes who is in its own, and a Switch
        chat is added to from inside it."""
        if (
            room.channel_type != "direct"
            or room.bridge_id is not None
            or not is_console_chat(room)
        ):
            require_membership_changeable_from_outside(room)
            return False
        if agent_id not in await self.room_store.get_agent_ids(session, room.id):
            raise MembershipFixed(
                "This is a direct chat: only the person and the agent in it "
                "can add to it."
            )
        return True

    async def add_users_to_room(
        self,
        agent_id: str,
        room_id: str,
        user_names: list[str],
    ) -> list[str]:
        """Add people to a room. Requires room membership (or being its owner,
        or the operator).

        In a room on a messaging app each name is resolved against the room's
        bridge, added to its external channel, and joined to the room; in a
        room with none, each is a member of the workspace by Switch name or
        email. Returns the names that could not be resolved (these were
        skipped); an empty list means everyone named was added.
        """
        async with self.session_factory() as session:
            await self._becomes_group_by_adding(
                session,
                agent_id,
                await self._require_room_roster_change(session, agent_id, room_id),
            )
        try:
            return await self.room_service.add_users_to_room(room_id, user_names)
        except ValueError as e:
            raise ValueError(f"Failed to add users: {str(e)}") from e

    async def remove_users_from_room(
        self, agent_id: str, room_id: str, user_names: list[str]
    ) -> list[RemovalMiss]:
        """Take people out of a bridged room by name, on the calling agent's
        behalf: the room policy's "remove_member", so the owner or a room
        admin, judged as the agent's owner. Never in a direct or group
        conversation. The departure names the calling agent as who removed
        them. Returns who did not go as asked (`RoomService.remove_users_from_room`).
        """
        async with self.session_factory() as session:
            caller = await self.agent_store.get(session, agent_id)
            if caller is None:
                raise ValueError(f"Unknown agent: {agent_id}")
            row = await self.room_store.get(session, room_id)
            names_owner = row is not None and await names_the_owner(
                session, row, user_names
            )
            room = await self._require_room_action(
                session,
                agent_id,
                room_id,
                "remove_owner" if names_owner else "remove_member",
            )
            require_membership_changeable_from_outside(room)
        try:
            return await self.room_service.remove_users_from_room(
                room_id, user_names, removed_by=caller.name
            )
        except ValueError as e:
            raise ValueError(f"Failed to remove users: {str(e)}") from e

    async def remove_agent_from_room(
        self, agent_id: str, room_id: str, agent_name: str
    ) -> None:
        """Remove an agent from a room on the calling agent's behalf.

        The room policy decides (`room_policy`): allowed when the caller's
        owner is the room's owner or a room admin, or owns the target and
        the target takes requests from the caller (or the caller can manage
        agents).
        Membership of the room is not required: an owner's assistant tidies
        rooms it was never in. Never in a direct or group conversation
        (`require_membership_changeable_from_outside`).
        """
        async with self.session_factory() as session:
            caller = await self.agent_store.get(session, agent_id)
            if caller is None:
                raise ValueError(f"Unknown agent: {agent_id}")
            room = await self.room_store.get(session, room_id)
            if room is None:
                raise ValueError(f"Room not found: {room_id}")
            require_membership_changeable_from_outside(room)
            target = await self.agent_store.get_by_name(session, agent_name)
            if target is None:
                raise ValueError(f"Failed to remove agent: unknown agent {agent_name}")
            if target.id not in await self.room_store.get_agent_ids(session, room_id):
                raise ValueError(
                    f"Failed to remove agent: {agent_name} is not in this room"
                )
            await self._require_action_on_agent(
                session, agent_id, room, "remove_member", target
            )
        await self.room_service.remove_agents_from_room(
            room_id, [target.id], removed_by_kind="agent", removed_by=caller.name
        )

    def run_service(self) -> RunService:
        """Runs over this service's stores; see ``agent_runs``."""
        from switch_core.agent_runs import RunService

        return RunService(
            room_store=self.room_store,
            agent_store=self.agent_store,
            session_factory=self.session_factory,
            client_lifecycle=self.client_lifecycle,
        )

    def room_yaml_service(self) -> RoomYamlService:
        """The template engine over this service's collaborators.

        Built here so the gateway's dependency and the agent operation wire
        it the same way; a collaborator added to ``RoomYamlService`` is then
        added once.
        """
        from switch_core.rooms_yaml import ConsoleRooms, RoomYamlService

        console_rooms = (
            ConsoleRooms(
                add_member=self._member_adder,
                require_can_join=self._member_join_check,
                post_as=self._member_poster,
            )
            if self._member_adder is not None
            and self._member_join_check is not None
            and self._member_poster is not None
            else None
        )
        return RoomYamlService(
            room_service=self.room_service,
            resource_service=self.resource_service,
            room_store=self.room_store,
            agent_store=self.agent_store,
            bridge_store=self.bridge_store,
            external_user_store=self.external_user_store,
            room_role_store=self.room_role_store,
            session_factory=self.session_factory,
            room_group_store=self.room_group_store,
            console_rooms=console_rooms,
            room_items=self.room_items,
            decisions=self.decisions,
            client_lifecycle=self.client_lifecycle,
            telemetry=self.telemetry,
            skills_enabled=skills_enabled(self.config.feature_flags),
        )

    async def _resolve_acting_identity(
        self, session: AsyncSession, agent_id: str
    ) -> tuple[Agent, Principal]:
        """Look up the calling agent and who it acts as.

        Returns ``(agent, acting)``. Used by moderation methods that perform
        resource-access checks on the agent's behalf. ``acting.id`` is who the
        agent acts for (`acting_owner_id`): None for an agent nobody owns, and
        for one owned by the bootstrap account.

        ``acting.is_admin`` is the owner's tenant-scoped administrative bit
        (``UserStore.administers``), not the global operator flag alone: the
        agent must not gain more than its owner holds in the tenant this
        request is bound to. `session` is already scoped there by the time an
        agent-bridge request reaches this method, so the read is the owner's
        membership in the same tenant the agent itself belongs to.
        ``acting.is_operator`` is the owner's operator bit, which the agent
        acts with too.
        """
        agent = await self.agent_store.get(session, agent_id)
        if agent is None:
            raise ValueError(f"Unknown agent: {agent_id}")
        owner_id = await acting_owner_id(session, agent)
        if owner_id is None:
            return agent, Principal(None, is_admin=False, is_operator=False)
        owner = await session.get(User, owner_id)
        if owner is None:
            return agent, Principal(owner_id, is_admin=False, is_operator=False)
        owner_is_admin = await administers_on_record(
            session,
            self.session_factory,
            self.user_store,
            owner,
            target_type="agent",
            target_id=agent.id,
            details={"event": "agent_acting"},
        )
        return agent, Principal(
            owner_id, is_admin=owner_is_admin, is_operator=owner.role == "admin"
        )

    async def _acting_principal(
        self, session: AsyncSession, agent_id: str
    ) -> Principal:
        """Who the calling agent acts as: its owner, with the owner's standing
        in this workspace (`_resolve_acting_identity`)."""
        _agent, acting = await self._resolve_acting_identity(session, agent_id)
        return acting

    async def _require_room_action(
        self,
        session: AsyncSession,
        agent_id: str,
        room_id: str,
        action: RoomAction,
        *,
        owns_target: bool = False,
    ) -> Room:
        """Authorize a room action on the calling agent's behalf, by the room
        policy (`room_policy`).

        The agent acts as its owner. Its owner is in the room when they take
        part in it (`RoomStore.involves`, which counts an agent of theirs in
        it); an agent nobody owns is in the rooms it is itself in. An agent
        that takes requests from people other than its owner gets the "in the
        room" tier at most (`others_can_address`), unless the action is a
        change to the room's settings and this request is its owner's alone
        (`acts_with_owner_rights`): otherwise anyone who may address it could
        change the room with its owner's rights.
        `owns_target` is whether the owner owns the thing acted on. Raises
        ValueError if the room is missing and `RoomPermissionError`, with the
        reason, if the owner may not.
        """
        agent, acting = await self._resolve_acting_identity(session, agent_id)
        owner_id = acting.id
        room = await self.room_store.get(session, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        principal = acting
        owner_rights = await acts_with_owner_rights(session, agent, owner_id, action)
        outside = RoomCaller(principal, in_room=False, owner_rights=owner_rights)
        if room_policy.allows(outside, room, action, owns_target=owns_target):
            return room
        in_room = await self._acts_in_room(session, agent_id, owner_id, room_id)
        # An agent of a room admin acts as a room admin, as it acts as its owner.
        room_admin = in_room and await room_admins.is_room_admin(
            session, self.room_store, room_id, owner_id
        )
        room_policy.require(
            RoomCaller(
                principal,
                in_room=in_room,
                owner_rights=owner_rights,
                room_admin=room_admin,
            ),
            room,
            action,
            owns_target=owns_target,
        )
        return room

    async def note_rooms_used(
        self, tenant_id: str, agent_id: str, room_ids: set[str]
    ) -> None:
        """The agent's sessions were just placed in `room_ids`: record when,
        for which of its rooms' skills it gets first (`note_rooms_used`).
        Nothing is written where skills are off."""
        if not skills_enabled(self.config.feature_flags):
            return
        async with tenant_session(self.session_factory, tenant_id) as session:
            await note_rooms_used(session, agent_id, room_ids)
            await session.commit()

    async def require_room_skills_action(
        self,
        session: AsyncSession,
        agent_id: str,
        room_id: str,
        *,
        owns_target: bool = False,
    ) -> Room:
        """Authorize changing a room's skills on the calling agent's behalf:
        its owner a room owner or admin, or, to take their own skill off,
        in the room (`room_policy`'s `skills`). Raises as
        `_require_room_action` does."""
        return await self._require_room_action(
            session, agent_id, room_id, "skills", owns_target=owns_target
        )

    async def _owner_writes_room(
        self, session: AsyncSession, agent_id: str, room_id: str
    ) -> bool:
        """Whether the calling agent's owner may change the room's settings
        (`room_policy`'s "configure", the owner tier), as a yes or no: the rule
        room roles follow."""
        agent, acting = await self._resolve_acting_identity(session, agent_id)
        room = await self.room_store.get(session, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        return room_policy.allows(
            RoomCaller(
                acting,
                in_room=False,
                owner_rights=await acts_with_owner_rights(
                    session, agent, acting.id, "configure"
                ),
            ),
            room,
            "configure",
        )

    async def _acts_in_room(
        self, session: AsyncSession, agent_id: str, owner_id: str | None, room_id: str
    ) -> bool:
        """Whether an agent acting for `owner_id` is in the room, for the room
        policy: the owner takes part in it, or, for an agent nobody owns, the
        agent itself is in it."""
        if owner_id is not None:
            return bool(
                await self.room_store.involved_room_ids(session, owner_id, [room_id])
            )
        return agent_id in await self.room_store.get_agent_ids(session, room_id)

    async def _require_action_on_agent(
        self,
        session: AsyncSession,
        agent_id: str,
        room: Room,
        action: RoomAction,
        target: Agent | None,
    ) -> None:
        """Authorize an agent acting on another agent in `room` (removing or
        aliasing it), by the room policy.

        The room's owner tier may, as for anything in the room. Owning the
        target counts only when the target takes requests from the calling
        agent (its addressing policy admits it) or the caller can manage
        agents: an owner who said "only me" did not let their other agents
        act for them on this one.
        """
        caller = await self.agent_store.get(session, agent_id)
        caller_owner_id = (
            await acting_owner_id(session, caller) if caller is not None else None
        )
        same_owner = (
            caller is not None
            and target is not None
            and caller_owner_id is not None
            and caller_owner_id == target.owner_id
        )
        admitted = same_owner and (
            caller is not None
            and target is not None
            and (
                target.id == caller.id
                or caller.can_manage_agents
                or await self._can_address(
                    session,
                    target,
                    room_id=room.id,
                    group_id=room.group_id,
                    sender_agent_id=agent_id,
                )
            )
        )
        try:
            await self._require_room_action(
                session, agent_id, room.id, action, owns_target=bool(admitted)
            )
        except RoomPermissionError:
            if same_owner and not admitted and target is not None:
                raise RoomPermissionError(
                    f"{target.name} belongs to your owner, but it doesn't take "
                    "requests from you and you don't have 'can manage agents', "
                    "so you can't change it in this room. Ask your owner, or "
                    "the room's owner."
                ) from None
            raise

    async def _require_room_roster_change(
        self, session: AsyncSession, agent_id: str, room_id: str
    ) -> Room:
        """Authorize changing a room's roster (inviting agents, adding users).

        Changing WHO is in a room must not be granted by a public
        ``write_visibility``: that would let any agent add itself to any
        default-visibility room and unlock the member-gated operations (read
        context, post). Confine roster changes to the room's owner, the
        operator, or an agent that is already a member. Administering the
        workspace is not enough: that would let an admin's agent into rooms
        the admin may not see.
        """
        _agent, acting = await self._resolve_acting_identity(session, agent_id)
        room = await self.room_store.get(session, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        if room_policy.is_room_owner(acting, room):
            return room
        member_ids = await self.room_store.get_agent_ids(session, room_id)
        if agent_id not in member_ids:
            raise PermissionError("Not authorized to change this room's membership")
        return room

    # ── Room roles ──────────────────────────────────────────────────────────

    async def define_room_role(
        self,
        agent_id: str,
        room_id: str,
        name: str,
        instructions: str,
        exclusive: bool,
    ) -> None:
        """Define a new role in a room: a room setting, so the owner tier."""
        async with self.session_factory() as session:
            await self._require_room_action(session, agent_id, room_id, "configure")
            await self.room_role_store.define_role(
                session, room_id, name, instructions, exclusive
            )
            emit_after_commit(
                session, self.telemetry, "room_role_defined", {"exclusive": exclusive}
            )
            await session.commit()

    async def edit_room_role(
        self,
        agent_id: str,
        room_id: str,
        name: str,
        instructions: str | None,
        exclusive: bool | None,
    ) -> None:
        """Edit a role's instructions/exclusivity. Requires write access.

        Edits take effect on the next assume; current holders keep what they
        already received.
        """
        async with self.session_factory() as session:
            await self._require_room_action(session, agent_id, room_id, "configure")
            await self.room_role_store.edit_role(
                session, room_id, name, instructions, exclusive
            )
            await session.commit()

    async def delete_room_role(self, agent_id: str, room_id: str, name: str) -> None:
        """Delete a role (and any lease on it). Requires write access."""
        async with self.session_factory() as session:
            await self._require_room_action(session, agent_id, room_id, "configure")
            await self.room_role_store.delete_role(session, room_id, name)
            emit_after_commit(session, self.telemetry, "room_role_deleted", {})
            await session.commit()

    async def _build_role_entries(
        self,
        session: AsyncSession,
        room_id: str,
        agent_id: str,
        roles: list[RoomRole],
        *,
        truncate: bool,
    ) -> list[dict[str, Any]]:
        """Build role descriptors with live holders and per-caller assumability.

        Shared by `list_room_roles` (`truncate=True`, yields a 200-char
        `instructions_preview`) and `get_room_role` (`truncate=False`, yields
        the full `instructions`). `held_by` is a list of holder objects (empty
        if free; a shared role may have several), each shaped as::

            {"name": <agent name>,
             "present_here": <bool>,
             "session_room": <room name> | null}

        `present_here` is True when the holder's assuming session is currently
        connected to *this* room; otherwise `session_room` names the room that
        session is looking at right now (a role lease survives room hops, so a
        holder can be live yet attending another room), or is null when no
        bound session can be located. `assumable_by_me` is True when the caller
        could `assume_role` it right now: the caller holds no other live lease,
        and the role is either non-exclusive or not live-held by someone else.
        """
        live_connection_ids = self.connections.live_connection_ids()
        leases = await self.room_role_store.live_leases_for_room(
            session, room_id, live_connection_ids
        )
        my_lease = await self.room_role_store.get_agent_live_lease(
            session, agent_id, live_connection_ids
        )
        # Resolve holder agent ids → names.
        holder_names: dict[str, str] = {}
        for lease_list in leases.values():
            for lease in lease_list:
                if lease.agent_id in holder_names:
                    continue
                holder = await self.agent_store.get(session, lease.agent_id)
                if holder is not None:
                    holder_names[lease.agent_id] = holder.name
        # Locate each holder's assuming session (cache room id → name).
        room_name_cache: dict[str, str] = {}

        async def _holder_room(lease: RoleLease) -> str | None:
            """The room the lease's holder is attending, if it can be told.

            Asked of the holder in the same order liveness is: the SDK session
            that took the seat knows its own room, and is the only thing that
            does once one connection carries several sessions — the
            connection's rooms are then the union of theirs, and naming one
            would be a guess. A seat taken without a session falls back to its
            connection, and to the binding row for callers predating
            connections.

            A controller-backed holder is here while it is connected and a
            member of this room. Switch does not know where its sessions are,
            so anywhere else it cannot be told.
            """
            controllers = self.connections.controllers
            if controllers.is_bound(lease.agent_id):
                if controllers.live_in_room(lease.agent_id, room_id):
                    return room_id
                return None
            if lease.session_id is not None:
                return self.connections.session_room(lease.agent_id, lease.session_id)
            if lease.transport_session_id is None:
                return None
            connection = self.connections.get(lease.transport_session_id)
            if connection is not None:
                return (
                    next(iter(connection.rooms)) if len(connection.rooms) == 1 else None
                )
            conn = await self.agent_session_store.get_connected_room(
                session, lease.transport_session_id
            )
            return conn[1] if conn is not None else None

        async def _locate(lease: RoleLease) -> tuple[bool, str | None]:
            """Return (present_here, session_room_name) for a lease."""
            holder_room_id = await _holder_room(lease)
            if holder_room_id is None:
                return False, None
            if holder_room_id == room_id:
                return True, None
            if holder_room_id not in room_name_cache:
                room = await self.room_store.get(session, holder_room_id)
                room_name_cache[holder_room_id] = (
                    room.name if room is not None else holder_room_id
                )
            return False, room_name_cache[holder_room_id]

        holders_by_role: dict[str, list[dict[str, Any]]] = {}
        for role_id, lease_list in leases.items():
            entries: list[dict[str, Any]] = []
            for lease in lease_list:
                name = holder_names.get(lease.agent_id)
                if name is None:
                    continue
                present_here, session_room = await _locate(lease)
                entries.append(
                    {
                        "name": name,
                        "present_here": present_here,
                        "session_room": session_room,
                    }
                )
            holders_by_role[role_id] = entries

        result: list[dict[str, Any]] = []
        for role in roles:
            held_entries = holders_by_role.get(role.id, [])
            held_by_ids = [lease.agent_id for lease in leases.get(role.id, [])]
            held_by_me = my_lease is not None and my_lease.role_id == role.id
            holds_other = my_lease is not None and not held_by_me
            blocked_exclusive = role.exclusive and any(
                hid != agent_id for hid in held_by_ids
            )
            entry: dict[str, Any] = {
                "name": role.name,
                "exclusive": role.exclusive,
                "held_by": held_entries,
                "assumable_by_me": not holds_other and not blocked_exclusive,
            }
            if truncate:
                entry["instructions_preview"] = role.instructions[:200]
            else:
                entry["instructions"] = role.instructions
            result.append(entry)
        return result

    async def list_room_items(self, agent_id: str, room_id: str) -> dict[str, Any]:
        """The room's items and, for each plugin and type among them, its
        instructions and accesses. Raises PermissionError unless the agent
        is in the room."""
        await self.require_room_member(agent_id, room_id)
        async with self._bound_session() as session:
            pairs = await _ROOM_ITEMS.list_for_room(session, room_id)
        return {
            "items": [agent_item(item, plugin) for item, plugin in pairs],
            "item_types": agent_item_types(pairs),
        }

    async def add_room_item(
        self, agent_id: str, room_id: str, plugin: str, type_: str, title: str
    ) -> dict[str, Any]:
        """A new item of `plugin`'s `type_` in the room, for an agent in it;
        made on behalf of the agent's owner."""
        await self.require_room_member(agent_id, room_id)
        if self.room_items is None:
            raise RuntimeError("This server keeps no items: plug-ins are not set up.")
        async with self._bound_session() as session:
            room = await self.room_store.get(session, room_id)
            agent = await self.agent_store.get(session, agent_id)
        if room is None or agent is None:
            raise ValueError(f"Room not found: {room_id}")
        item, found = await self.room_items.create_item(
            room.tenant_id,
            room,
            plugin_slug=plugin,
            type_=type_,
            ref=None,
            title=title,
            summary={},
            created_by=agent.owner_id,
        )
        return agent_item(item, found)

    async def get_item_pass(
        self, agent_id: str, item_id: str, access: str, *, switch_url: str
    ) -> dict[str, Any]:
        """A pass to the item for the agent, which must be in the item's
        room, for an access the item's type lists, and the address to use it
        at: the plug-in's store through Switch's relay, at `switch_url`, the
        address the agent reached Switch at (`plugins/relay.py`). An agent
        may be somewhere the store itself cannot be reached from. A store
        Switch keeps is at that same address (`plugins/kept_store.py`)."""
        async with self._bound_session() as session:
            found = await _ROOM_ITEMS.get(session, item_id)
        if found is None:
            raise ValueError(f"There is no item {item_id!r}.")
        item, plugin = found
        await self.require_room_member(agent_id, item.room_id)
        issued = issue_pass(
            self.config.keyring,
            item,
            plugin,
            access=access,
            subject=agent_id,
            subject_kind="agent",
            url=lambda plugin: (
                kept_store_url(switch_url, plugin.id, self.config.https_hosts)
                if plugin.kept
                else relay_url(switch_url, plugin.id, self.config.https_hosts)
            ),
        )
        return {
            "pass": issued.token,
            "url": issued.url,
            "expires_at": issued.expires_at.isoformat(),
        }

    async def _require_kept_item_services(
        self, agent_id: str, item_id: str
    ) -> tuple[RoomItems, ItemFiles, Any, Any]:
        if self.room_items is None or self.item_files is None:
            raise RuntimeError("This server keeps no items: plug-ins are not set up.")
        async with self._bound_session() as session:
            found = await _ROOM_ITEMS.get(session, item_id)
        if found is None:
            raise ValueError(f"There is no item {item_id!r}.")
        item, plugin = found
        await self.require_room_member(agent_id, item.room_id)
        return self.room_items, self.item_files, item, plugin

    async def list_item_files(
        self, agent_id: str, item_id: str, *, version: int | None = None
    ) -> dict[str, Any]:
        """List files in a room item kept by Switch (`page` or `files` kind)."""
        room_items, item_files, item, plugin = await self._require_kept_item_services(
            agent_id, item_id
        )
        return await list_kept_item_files(
            room_items=room_items,
            item_files=item_files,
            item=item,
            plugin=plugin,
            version=version,
        )

    async def read_item_file(
        self,
        agent_id: str,
        item_id: str,
        path: str,
        *,
        version: int | None = None,
    ) -> dict[str, Any]:
        """Read one UTF-8 text file from a room item kept by Switch."""
        room_items, item_files, item, plugin = await self._require_kept_item_services(
            agent_id, item_id
        )
        return await read_kept_item_file(
            room_items=room_items,
            item_files=item_files,
            item=item,
            plugin=plugin,
            path=path,
            version=version,
        )

    async def write_item_files(
        self,
        agent_id: str,
        item_id: str,
        files: dict[str, str],
        *,
        replace: bool = False,
        delete: list[str] | None = None,
        labels: dict[str, dict[str, str]] | None = None,
        content_types: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Write or update UTF-8 text files in a room item kept by Switch."""
        room_items, item_files, item, plugin = await self._require_kept_item_services(
            agent_id, item_id
        )
        return await write_kept_item_files(
            room_items=room_items,
            item_files=item_files,
            item=item,
            plugin=plugin,
            files=files,
            replace=replace,
            delete=delete,
            labels=labels,
            content_types=content_types,
        )

    async def delete_item_file(
        self, agent_id: str, item_id: str, path: str
    ) -> dict[str, Any]:
        """Delete one file from a room item kept by Switch."""
        room_items, item_files, item, plugin = await self._require_kept_item_services(
            agent_id, item_id
        )
        return await delete_kept_item_file(
            room_items=room_items,
            item_files=item_files,
            item=item,
            plugin=plugin,
            path=path,
        )

    async def plugin_maker(self, agent_id: str, doing: str) -> tuple[Agent, User, bool]:
        """The agent, the person it makes plug-ins for and whether that
        person administers the workspace, for what an agent does with the
        packages of plug-ins Switch hosts (`doing`, as "publish a plug-in").

        Raises PermissionError, with a sentence to relay, for an agent nobody
        owns: a package is somebody's draft."""
        async with self._bound_session() as session:
            agent, acting = await self._resolve_acting_identity(session, agent_id)
            owner = (
                await session.get(User, acting.id) if acting.id is not None else None
            )
        if owner is None:
            raise PermissionError(
                f"Only an agent somebody owns can {doing}: what it uploads is "
                "its owner's draft."
            )
        return agent, owner, acting.is_admin

    async def plugin_publisher(self, agent_id: str, doing: str) -> tuple[Agent, User]:
        """The agent and its owner, for what only a workspace admin's agent
        does with the plug-ins Switch hosts (`doing`, as "ask for a plug-in's
        version to be made live").

        Raises PermissionError, with a sentence to relay, unless the agent's
        owner administers the workspace: a plug-in is installed for everyone
        in it."""
        agent, owner, is_admin = await self.plugin_maker(agent_id, doing)
        if not is_admin:
            raise PermissionError(
                f"Only a workspace admin's agent can {doing}: your owner is not "
                "an admin of this workspace. What you uploaded stays their "
                "draft, on their Apps page in the dashboard: tell them a "
                "workspace admin makes it live from there."
            )
        return agent, owner

    async def list_room_roles(
        self, agent_id: str, room_id: str
    ) -> list[dict[str, Any]]:
        """List a room's roles with live holders and per-caller assumability.

        Each entry carries a 200-char `instructions_preview`; use
        `get_room_role` for a single role's full untruncated instructions. See
        `_build_role_entries` for the `held_by` / `assumable_by_me` semantics.
        """
        async with self.session_factory() as session:
            roles = await self.room_role_store.list_roles(session, room_id)
            return await self._build_role_entries(
                session, room_id, agent_id, roles, truncate=True
            )

    async def get_room_role(
        self, agent_id: str, room_id: str, role_name: str
    ) -> dict[str, Any]:
        """Get one role's FULL untruncated instructions plus live holders.

        Unlike `list_room_roles` (and the role entries in `get_room_detail`),
        which truncate to a 200-char `instructions_preview`, this returns the
        complete `instructions`. Requires the caller to be a member of the
        room. Raises ValueError if no role with `role_name` exists in the room.
        See `_build_role_entries` for the `held_by` / `assumable_by_me`
        semantics.
        """
        await self.require_room_member(agent_id, room_id)
        async with self.session_factory() as session:
            role = await self.room_role_store.get_role(session, room_id, role_name)
            if role is None:
                raise ValueError(f"Role '{role_name}' not found in this room")
            entries = await self._build_role_entries(
                session, room_id, agent_id, [role], truncate=False
            )
            return entries[0]

    async def assume_room_role(
        self,
        agent_id: str,
        room_id: str,
        role_name: str,
        transport_session_id: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        """Assume a role, acquiring its lease. Returns the role instruction delta.

        Requires room membership. Rejects if the caller already holds a lease,
        or if the role is exclusive and live-held by another agent.

        `session_id` is the caller's SDK session when it named one. It becomes
        the lease's holder: what keeps it alive, and who may renew it. Without
        one the holder is `transport_session_id`, which must renew its own
        heartbeat to keep the seat.
        """
        async with self.session_factory() as session:
            # Membership check (assume is open to any member; exclusivity is the
            # only gate beyond that).
            room = await self.require_room_member(agent_id, room_id)
            role = await self.room_role_store.get_role(session, room_id, role_name)
            if role is None:
                raise ValueError(f"Role '{role_name}' not found in this room")
            live_connection_ids = self.connections.live_connection_ids()
            prior = await self.room_role_store.get_agent_live_lease(
                session, agent_id, live_connection_ids
            )
            already_held = prior is not None and prior.role_id == role.id
            await self.room_role_store.acquire_lease(
                session,
                role,
                agent_id,
                transport_session_id,
                session_id,
                live_connection_ids,
            )
            await session.commit()
            result = {"role": role.name, "instructions": role.instructions}
            resolved_name = role.name
        if not already_held:
            await self._post_role_change_notice(
                agent_id,
                require_tenant_id(),
                room.transport_room_id,
                f"assumed the `{resolved_name}` role",
            )
        return result

    async def release_room_role(self, agent_id: str) -> None:
        """Release the caller's role lease, if any. Idempotent.

        If a live lease is dropped, announce the release in its room.
        """
        async with self.session_factory() as session:
            live_connection_ids = self.connections.live_connection_ids()
            live = await self.room_role_store.get_agent_live_lease(
                session, agent_id, live_connection_ids
            )
            released_role: str | None = None
            room: Room | None = None
            if live is not None:
                released_role = await self.room_role_store.agent_room_role(
                    session, live.room_id, agent_id, live_connection_ids
                )
                room = await self.room_store.get(session, live.room_id)
            await self.room_role_store.release_lease(session, agent_id)
            await session.commit()
        if released_role is not None and room is not None:
            await self._post_role_change_notice(
                agent_id,
                room.tenant_id,
                room.transport_room_id,
                f"released the `{released_role}` role",
            )

    async def touch_role_lease(self, agent_id: str, holder: str | None) -> bool:
        """Refresh `holder`'s role-lease heartbeat. False if it holds none.

        `holder` is the caller's SDK session id, or the connection it called
        on when it named no session. A caller that identified itself as
        neither renews only a lease no session owns.
        """
        async with self.session_factory() as session:
            refreshed = await self.room_role_store.touch_lease(
                session, agent_id, holder
            )
            await session.commit()
            return refreshed

    async def touch_connection(self, agent_id: str, room_id: str) -> None:
        """Refresh a session_addressable agent's room-scoped liveness heartbeat.

        Called on a fast cadence (every ~2s) by the channel process for the
        room it is currently connected to, decoupled from the long-poll. This
        is the authoritative liveness signal for session_addressable agents,
        letting AgentSessionStore.SESSION_TTL stay short so a closed/crashed
        session drops to "no session" within seconds.
        """
        await self.require_room_member(agent_id, room_id)
        async with self.session_factory() as session:
            await self.agent_session_store.touch_heartbeat(session, agent_id, room_id)
            await session.commit()

    async def list_reference_types(self, agent_id: str) -> list[dict[str, Any]]:
        """Enumerate the Reference types the calling agent may pick from.

        The set is per-caller: every built-in, plus every user-defined type
        the agent's owner can read. Each entry carries `type`,
        `display_name`, `instructions`, `value_schema`, `value_hint` and
        `origin`. Used by agents preparing a `create_reference` call.

        An ownerless agent resolves as an anonymous principal and sees the
        built-ins plus the public types; reading the list needs no owner.
        """
        async with self.session_factory() as session:
            _agent, acting = await self._resolve_acting_identity(session, agent_id)
            views = await self.resource_service.list_reference_types_for_principal(
                session, acting
            )
        return [
            view.spec.to_public_dict(origin="builtin" if view.is_builtin else "user")
            for view in views
        ]

    async def create_reference(
        self,
        agent_id: str,
        *,
        type: str,
        name: str,
        description: str,
        instructions: str,
        value: dict[str, Any],
        read_visibility: str = "private",
        write_visibility: str = "private",
    ) -> Reference:
        """Create a Reference owned by the calling agent's user.

        Raises ValueError on validation failure or if the agent has no
        owner (anonymous agents cannot own resources).
        """
        async with self.session_factory() as session:
            _agent, acting = await self._resolve_acting_identity(session, agent_id)
            if acting.id is None:
                raise ValueError(
                    f"Agent {agent_id} has no owner_id and cannot own a reference"
                )
            ref = await self.resource_service.create_reference(
                session,
                owner=acting,
                read_visibility=read_visibility,
                write_visibility=write_visibility,
                type=type,
                name=name,
                description=description,
                instructions=instructions,
                value=value,
                created_by_kind="agent",
            )
            await session.commit()
        return ref

    async def attach_reference_to_room_as_agent(
        self, agent_id: str, room_id: str, reference_id: str
    ) -> None:
        """Attach an existing Reference to a room on the agent's behalf.

        The agent's owner must be able to read the reference and be in the
        room (`room_policy`).
        """
        async with self.session_factory() as session:
            _agent, acting = await self._resolve_acting_identity(session, agent_id)
            if acting.id is None:
                raise ValueError(
                    f"Agent {agent_id} has no owner_id and cannot attach references"
                )
            await self._require_room_action(session, agent_id, room_id, "attach")
            await self.resource_service.attach_reference_to_room(
                session, room_id, reference_id, principal=acting
            )
            await session.commit()

    async def list_all_references(
        self,
        agent_id: str,
        name_contains: str | None,
        type: str | None,
        owner_name: str | None,
        current_room_id: str | None,
    ) -> list[dict[str, Any]]:
        """List the references the agent's owner may read, across the instance.

        Filters are ANDed; a None filter is ignored. `owner_name` is matched
        against the resolved owner name exactly, like `list_agents`, so a name
        no user carries yields an empty list. Rows carry no `value`: this is
        discovery, and the value arrives via `list_references` once attached.

        When `current_room_id` is given, each row reports whether it is already
        attached to that room; when it is None the key is left out entirely, so
        an absent key never reads as "not attached".
        """
        async with self.session_factory() as session:
            _agent, acting = await self._resolve_acting_identity(session, agent_id)
            if acting.id is None:
                raise ValueError(
                    f"Agent {agent_id} has no owner_id and cannot list references"
                )
            pairs = await self.resource_service.list_references_with_owner_names(
                session,
                acting,
                name_contains=name_contains,
                type=type,
                owner_name=owner_name,
            )
            attached_ids: set[str] | None = None
            if current_room_id is not None:
                attached_ids = await self.resource_service.list_room_reference_ids(
                    session, current_room_id
                )
            return [
                self.resource_service.reference_to_summary(
                    ref,
                    name,
                    attached_to_current_room=None
                    if attached_ids is None
                    else ref.id in attached_ids,
                )
                for ref, name in pairs
            ]

    async def link_rooms(
        self,
        agent_id: str,
        source_room_id: str,
        target_room_id: str,
        label: str,
    ) -> dict[str, Any]:
        """Create a directed link from source_room_id → target_room_id.

        Requires write access to the source room and read access to the
        target, whose name and description the link shows.
        """
        async with self.session_factory() as session:
            await self._require_room_action(
                session, agent_id, source_room_id, "configure"
            )
            await self._require_room_action(session, agent_id, target_room_id, "read")
            result = await self.resource_service.attach_linked_room(
                session,
                source_room_id=source_room_id,
                target_room_id=target_room_id,
                label=label,
            )
            await session.commit()
        return result

    async def unlink_rooms(
        self,
        agent_id: str,
        source_room_id: str,
        target_room_id: str,
    ) -> None:
        """Remove the directed link from source_room_id → target_room_id.

        The inverse of ``link_rooms``. Raises LookupError if no such link
        exists, so the caller gets a clear error rather than a silent no-op.

        Requires write access to the source room.
        """
        async with self.session_factory() as session:
            await self._require_room_action(
                session, agent_id, source_room_id, "configure"
            )
            removed = await self.resource_service.detach_linked_room(
                session,
                source_room_id=source_room_id,
                target_room_id=target_room_id,
            )
            if not removed:
                raise LookupError(f"No link from {source_room_id} to {target_room_id}")
            await session.commit()

    # ── Room schedules ───────────────────────────────────────────────────

    async def list_room_schedules(
        self, agent_id: str, room_id: str
    ) -> list[dict[str, Any]]:
        """A room's schedules, for an agent whose owner may read the room."""
        async with self.session_factory() as session:
            await self._require_room_action(session, agent_id, room_id, "read")
            schedules = await RoomScheduleStore().for_room(session, room_id)
            return [
                await self._schedule_view(session, schedule, agent_id)
                for schedule in schedules
            ]

    async def create_room_schedule(
        self,
        agent_id: str,
        room_id: str,
        *,
        agents: list[str],
        text: str,
        cron: str | None,
        run_at: datetime | None,
        timezone: str,
    ) -> dict[str, Any]:
        """Set up a schedule in a room, speaking as the calling agent.

        Takes what a person needs to change the room's schedules, asked of
        the agent's owner, and the agent has to be in the room it schedules
        into: the message goes out as it.
        """
        async with self.session_factory() as session:
            caller = await self._require_schedule_change(session, agent_id, room_id)
            agent_ids = await self._schedule_audience(session, room_id, agents)
            _check_schedule_text(text)
            next_run_at = await _scheduled_first_run(
                session,
                self.room_store,
                room_id,
                agent_ids,
                cron,
                run_at,
                timezone,
                ScheduleLimits.from_config(self.config),
                adding=True,
            )
            assert caller.owner_id is not None
            schedule = await RoomScheduleStore().create(
                session,
                RoomSchedule(
                    room_id=room_id,
                    author_id=caller.owner_id,
                    author_agent_id=caller.id,
                    agent_ids=agent_ids,
                    text=text,
                    cron=cron,
                    run_at=run_at,
                    timezone=timezone,
                    paused=False,
                    next_run_at=next_run_at,
                ),
            )
            view = await self._schedule_view(session, schedule, agent_id)
            await report_schedule_created(session, self.telemetry, schedule)
            await session.commit()
        return view

    async def update_room_schedule(
        self,
        agent_id: str,
        room_id: str,
        schedule_id: str,
        *,
        agents: list[str],
        text: str,
        cron: str | None,
        run_at: datetime | None,
        timezone: str,
    ) -> dict[str, Any]:
        """Replace what one of the calling agent's own schedules says, to whom and when."""
        async with self.session_factory() as session:
            await self._require_schedule_change(session, agent_id, room_id)
            schedule = await self._own_schedule(session, agent_id, room_id, schedule_id)
            agent_ids = await self._schedule_audience(session, room_id, agents)
            _check_schedule_text(text)
            schedule.next_run_at = await _scheduled_first_run(
                session,
                self.room_store,
                room_id,
                agent_ids,
                cron,
                run_at,
                timezone,
                ScheduleLimits.from_config(self.config),
                adding=False,
            )
            schedule.agent_ids = agent_ids
            schedule.text = text
            schedule.cron = cron
            schedule.run_at = run_at
            schedule.timezone = timezone
            await session.flush()
            view = await self._schedule_view(session, schedule, agent_id)
            await session.commit()
        return view

    async def pause_room_schedule(
        self, agent_id: str, room_id: str, schedule_id: str, *, paused: bool
    ) -> dict[str, Any]:
        """Pause one of the calling agent's own schedules, or resume it from now."""
        async with self.session_factory() as session:
            await self._require_schedule_change(session, agent_id, room_id)
            schedule = await self._own_schedule(session, agent_id, room_id, schedule_id)
            if not paused and schedule.paused:
                try:
                    schedule.next_run_at = first_run(
                        cron=schedule.cron,
                        run_at=schedule.run_at,
                        timezone=schedule.timezone,
                        now=datetime.now(UTC),
                    )
                except ScheduleError as e:
                    raise ValueError(str(e)) from e
            if paused and not schedule.paused:
                await report_schedule_removed(
                    session,
                    self.telemetry,
                    schedule,
                    change="paused",
                    removed_by="agent",
                )
            schedule.paused = paused
            await session.flush()
            view = await self._schedule_view(session, schedule, agent_id)
            await session.commit()
        return view

    async def delete_room_schedule(
        self, agent_id: str, room_id: str, schedule_id: str
    ) -> None:
        """Delete one of the calling agent's own schedules."""
        async with self.session_factory() as session:
            await self._require_schedule_change(session, agent_id, room_id)
            schedule = await self._own_schedule(session, agent_id, room_id, schedule_id)
            await report_schedule_removed(
                session, self.telemetry, schedule, change="deleted", removed_by="agent"
            )
            await RoomScheduleStore().delete(session, schedule)
            await session.commit()

    async def _require_schedule_change(
        self, session: AsyncSession, agent_id: str, room_id: str
    ) -> Agent:
        """The calling agent, once it may change the room's schedules: its owner
        may manage the room, and the agent is in it."""
        agent, acting = await self._resolve_acting_identity(session, agent_id)
        owner_id = acting.id
        if owner_id is None:
            raise PermissionError(
                "An agent nobody owns cannot set up schedules: a schedule "
                "carries its owner's authority."
            )
        room = await self.room_store.get(session, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        # A room setting (`room_policy`), so the room admin tier, and not for
        # an agent others may address: a schedule carries its owner's authority.
        where = await room_admins.standing(session, self.room_store, room_id, owner_id)
        if not room_policy.allows(
            RoomCaller(
                acting,
                in_room=where.in_room,
                owner_rights=await acts_with_owner_rights(
                    session, agent, owner_id, "configure"
                ),
                room_admin=where.room_admin,
            ),
            room,
            "configure",
        ):
            raise PermissionError(
                "Changing a room's schedules takes the right to manage the room "
                "(its owner or a room admin), and your owner "
                "does not have it here."
            )
        if agent_id not in set(await self.room_store.get_agent_ids(session, room_id)):
            raise PermissionError(
                "You can only set up schedules in a room you are in: they are posted as you."
            )
        return agent

    async def _own_schedule(
        self, session: AsyncSession, agent_id: str, room_id: str, schedule_id: str
    ) -> RoomSchedule:
        schedule = await RoomScheduleStore().get(session, schedule_id)
        if schedule is None or schedule.room_id != room_id:
            raise LookupError(f"No schedule {schedule_id} in room {room_id}")
        if schedule.author_agent_id != agent_id:
            raise PermissionError(
                "You can only change the schedules you set up yourself. Ask someone "
                "who manages the room to change this one."
            )
        return schedule

    async def _schedule_audience(
        self, session: AsyncSession, room_id: str, names: list[str]
    ) -> list[str]:
        """The ids of the agents in the room called `names`."""
        if not names:
            raise ValueError(
                "Name at least one agent in the room for the schedule to address."
            )
        by_name: dict[str, str] = {}
        for member_id in await self.room_store.get_agent_ids(session, room_id):
            member = await self.agent_store.get(session, member_id)
            if member is not None:
                by_name[member.name] = member.id
        missing = [name for name in names if name.lstrip("@") not in by_name]
        if missing:
            raise ValueError(
                "A schedule can only address agents in its room. Not here: "
                + ", ".join(missing)
            )
        return list(dict.fromkeys(by_name[name.lstrip("@")] for name in names))

    async def _schedule_view(
        self, session: AsyncSession, schedule: RoomSchedule, agent_id: str
    ) -> dict[str, Any]:
        names = []
        for addressed in schedule.agent_ids:
            agent = await self.agent_store.get(session, addressed)
            names.append(agent.name if agent is not None else addressed)
        return {
            "id": schedule.id,
            "agents": names,
            "text": schedule.text,
            "cron": schedule.cron,
            "run_at": schedule.run_at.isoformat() if schedule.run_at else None,
            "timezone": schedule.timezone,
            "paused": schedule.paused,
            "next_run_at": schedule.next_run_at.isoformat()
            if schedule.next_run_at
            else None,
            "last_run_at": schedule.last_run_at.isoformat()
            if schedule.last_run_at
            else None,
            "last_skipped_at": schedule.last_skipped_at.isoformat()
            if schedule.last_skipped_at
            else None,
            "last_skip_reason": schedule.last_skip_reason,
            "set_up_by_you": schedule.author_agent_id == agent_id,
        }

    async def list_all_rooms(
        self,
        agent_id: str,
        *,
        include_archived: bool,
        name_contains: str | None,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[Room], str | None]:
        """One page of the rooms the agent may see, oldest first, and the
        cursor for the next page (None on the last): every room its owner may
        read, plus those it is a member of. Archived rooms are excluded unless
        `include_archived` is set."""
        if not 1 <= limit <= LIST_ALL_ROOMS_MAX:
            raise ValueError(f"limit must be between 1 and {LIST_ALL_ROOMS_MAX}")
        async with self.session_factory() as session:
            _agent, acting = await self._resolve_acting_identity(session, agent_id)
            rooms = await self.room_store.page_all(
                session,
                include_archived=include_archived,
                name_contains=name_contains,
                limit=limit + 1,
                after=_decode_room_cursor(cursor) if cursor is not None else None,
                reader=acting,
                member_agent_id=agent_id,
            )
        if len(rooms) <= limit:
            return rooms, None
        rooms = rooms[:limit]
        last = rooms[-1]
        return rooms, _encode_room_cursor(last.created_at, last.id)

    async def rooms_visible_to(
        self, session: AsyncSession, agent_id: str, *, include_archived: bool
    ) -> list[Room]:
        """The rooms the agent's owner may read, plus those the agent is in."""
        _agent, acting = await self._resolve_acting_identity(session, agent_id)
        return await self.room_store.list_visible_to_agent(
            session,
            reader=acting,
            member_agent_id=agent_id,
            include_archived=include_archived,
        )

    async def _room_visibility(
        self, session: AsyncSession, agent_id: str
    ) -> ColumnElement[bool]:
        """True for a `Room` row among `rooms_visible_to`, archived or not."""
        _agent, acting = await self._resolve_acting_identity(session, agent_id)
        return visible_to_agent(acting, agent_id=agent_id)

    async def list_room_groups(self, agent_id: str) -> list[dict[str, Any]]:
        """List every room group on the instance, with room counts and paths.

        Returns dicts of ``{id, name, description, parent_group_id, room_count,
        path}`` where `path` is the root-first ancestry (e.g. "Parent / Child")
        and `room_count` is the number of rooms directly in that group that
        the agent may see.
        """
        async with self.session_factory() as session:
            result = await session.execute(select(RoomGroup))
            groups = list(result.scalars().all())
            visible = await self.rooms_visible_to(
                session, agent_id, include_archived=True
            )
        counts = Counter(r.group_id for r in visible if r.group_id is not None)

        by_id = {g.id: g for g in groups}

        def path_of(group_id: str) -> str:
            names: list[str] = []
            cursor: str | None = group_id
            seen: set[str] = set()
            while cursor is not None and cursor not in seen:
                seen.add(cursor)
                g = by_id.get(cursor)
                if g is None:
                    break
                names.append(g.name)
                cursor = g.parent_group_id
            return " / ".join(reversed(names))

        out = [
            {
                "id": g.id,
                "name": g.name,
                "description": g.description,
                "parent_group_id": g.parent_group_id,
                "room_count": counts.get(g.id, 0),
                "path": path_of(g.id),
            }
            for g in groups
        ]
        out.sort(key=lambda d: str(d["path"]))
        return out

    async def _room_group_path(self, session: AsyncSession, group: RoomGroup) -> str:
        """Root-first ancestry path for a single group (e.g. "Parent / Child")."""
        names: list[str] = []
        cursor: RoomGroup | None = group
        seen: set[str] = set()
        while cursor is not None and cursor.id not in seen:
            seen.add(cursor.id)
            names.append(cursor.name)
            parent_id = cursor.parent_group_id
            cursor = (
                await self.room_group_store.get(session, parent_id)
                if parent_id is not None
                else None
            )
        return " / ".join(reversed(names))

    async def create_room_group(
        self,
        agent_id: str,
        name: str,
        description: str | None,
        color: str | None,
        parent_group_name: str | None,
    ) -> dict[str, Any]:
        """Create a room group, optionally nested under an existing parent
        (a path, bare name or id). Returns the new group's detail dict.

        Raises ValueError if `parent_group_name` is unknown or ambiguous, or if
        the parent already has a group with this name, and PermissionError
        unless the agent's owner administers the workspace: groups are shared
        and have no owner of their own.
        """
        async with self.session_factory() as session:
            _agent, acting = await self._resolve_acting_identity(session, agent_id)
            if not acting.is_admin:
                raise PermissionError(
                    "Only a workspace admin's agent can create room groups."
                )
            parent_group_id = await self._resolve_group_name(session, parent_group_name)
            group = await self.room_group_store.create(
                session,
                name=name,
                description=description,
                color=color,
                parent_group_id=parent_group_id,
            )
            emit_after_commit(
                session,
                self.telemetry,
                "room_group_created",
                {"has_parent": parent_group_id is not None},
            )
            result: dict[str, Any] = {
                "id": group.id,
                "name": group.name,
                "description": group.description,
                "color": group.color,
                "parent_group_id": group.parent_group_id,
                "room_count": 0,
                "path": await self._room_group_path(session, group),
                "member_rooms": [],
                "child_groups": [],
            }
            await session.commit()
        return result

    async def get_room_group_detail(
        self, agent_id: str, group_id: str
    ) -> dict[str, Any]:
        """Return one room group's detail: its fields, ancestry path, the rooms
        directly in it that the agent may see, and its immediate child groups.

        Raises ValueError if the group does not exist.
        """
        async with self.session_factory() as session:
            group = await self.room_group_store.get(session, group_id)
            if group is None:
                raise ValueError(f"Room group not found: {group_id}")

            member_rooms = [
                {"id": r.id, "name": r.name}
                for r in await self.rooms_visible_to(
                    session, agent_id, include_archived=True
                )
                if r.group_id == group_id
            ]

            child_rows = await session.execute(
                select(RoomGroup.id, RoomGroup.name).where(
                    RoomGroup.parent_group_id == group_id
                )
            )
            child_groups = [
                {"id": cid, "name": cname} for cid, cname in child_rows.all()
            ]

            return {
                "id": group.id,
                "name": group.name,
                "description": group.description,
                "color": group.color,
                "parent_group_id": group.parent_group_id,
                "room_count": len(member_rooms),
                "path": await self._room_group_path(session, group),
                "member_rooms": member_rooms,
                "child_groups": child_groups,
            }

    async def list_agents(
        self,
        agent_id: str,
        name_contains: str | None,
        owner_name: str | None,
        known_agent_type: str | None,
    ) -> list[dict[str, Any]]:
        """List agents on the instance as summary dicts, optionally filtered.

        Filters are ANDed; a None filter is ignored. `name_contains` is a
        case-insensitive substring on the agent name; `owner_name` and
        `known_agent_type` are exact matches. Sorted by name.
        """
        async with self.session_factory() as session:
            summaries = await list_agent_summaries(
                session,
                self.agent_store,
                self.user_store,
                name_contains=name_contains,
                owner_name=owner_name,
                known_agent_type=known_agent_type,
            )
            viewer = await self._acting_principal(session, agent_id)
        return [agent_facing_summary(shown_to(viewer, s)) for s in summaries]

    async def get_agent_detail(
        self, agent_id: str, target_agent_id: str
    ) -> AgentDetail:
        """Return full detail for `target_agent_id`, mirroring the gateway
        GET /agents/{id}, as its owner would be shown it (`shown_to`).
        Readable by any authenticated agent.

        Raises ValueError if the target agent does not exist.
        """
        async with self.session_factory() as session:
            agent = await self.agent_store.get(session, target_agent_id)
            if agent is None:
                raise ValueError(f"Agent not found: {target_agent_id}")
            detail = await assemble_agent_detail(
                session,
                agent=agent,
                visible=await self._room_visibility(session, agent_id),
                agent_store=self.agent_store,
                room_store=self.room_store,
                user_store=self.user_store,
                agent_session_store=self.agent_session_store,
                room_role_store=self.room_role_store,
                connections=self.connections,
            )
            return shown_to(await self._acting_principal(session, agent_id), detail)

    async def get_agent_addressing(
        self, agent_id: str, target_agent_id: str
    ) -> AgentAddressing:
        """Who may address `target_agent_id`, as `agent_id` may see it: the
        rules with their names when an agent reads its own, the policy's kind
        alone otherwise.

        Raises ValueError if the target agent does not exist.
        """
        async with self.session_factory() as session:
            agent = await self.agent_store.get(session, target_agent_id)
            if agent is None:
                raise ValueError(f"Agent not found: {target_agent_id}")
            return await describe_addressing(
                session, agent=agent, with_rules=agent_id == target_agent_id
            )

    async def require_same_owner(self, agent_id: str, target_agent_id: str) -> None:
        """Refuse unless the calling agent's owner owns `target_agent_id`.

        Raises ValueError if either agent is missing, PermissionError if the
        owners differ.
        """
        async with self.session_factory() as session:
            requester = await self.agent_store.get(session, agent_id)
            if requester is None:
                raise ValueError(f"Agent not found: {agent_id}")
            target = await self.agent_store.get(session, target_agent_id)
            if target is None:
                raise ValueError(f"Agent not found: {target_agent_id}")
            require_manage(
                Principal(
                    await acting_owner_id(session, requester),
                    is_admin=False,
                    is_operator=False,
                ),
                target.owner_id,
            )

    async def update_agent_detail(
        self, agent_id: str, target_agent_id: str, update: AgentProfileUpdate
    ) -> AgentDetail:
        """Write a validated profile update to an agent and return its fresh
        detail.

        Owner-only, as `require_same_owner`.
        """
        await self.require_same_owner(agent_id, target_agent_id)
        async with self.session_factory() as session:
            target = await self.agent_store.get(session, target_agent_id)
            if target is None:
                raise ValueError(f"Agent not found: {target_agent_id}")
            profile_changed = any(
                key in update.columns and update.columns[key] != getattr(target, key)
                for key in ("icon_url", "display_name")
            )
            if update.columns:
                await self.agent_store.update(
                    session, target_agent_id, **update.columns
                )
                await session.commit()
                if {"description", "display_name"} & update.columns.keys():
                    await self.update_bridge_identities(target_agent_id)
            if profile_changed:
                await self._agent_profile_changed(target_agent_id)

            refreshed = await self.agent_store.get(session, target_agent_id)
            assert refreshed is not None
            await session.refresh(refreshed)
            return await assemble_agent_detail(
                session,
                agent=refreshed,
                visible=await self._room_visibility(session, agent_id),
                agent_store=self.agent_store,
                room_store=self.room_store,
                user_store=self.user_store,
                agent_session_store=self.agent_session_store,
                room_role_store=self.room_role_store,
                connections=self.connections,
            )

    async def channel_web_url(self, room: Room) -> str | None:
        """An https link to the room's channel on its app, or None."""
        return await channel_web_url(self.collab_lifecycle, room)

    async def get_room_detail(
        self, agent_id: str, room_id: str
    ) -> RoomDetailDescriptor:
        """Get full detail for a room the agent is a member of.

        Raises PermissionError if the agent is not a member of the room.
        Membership is the only gate today; the broader capability/ACL model
        is the separate authorization rework.
        """
        await self.require_room_member(agent_id, room_id)

        async with self.session_factory() as session:
            room = await self.room_store.get(session, room_id)
            if room is None:
                raise ValueError(f"Room not found: {room_id}")

            agent_ids = await self.room_store.get_agent_ids(session, room_id)
            client_ids = await self.room_store.get_client_ids(session, room_id)

            id_to_name: dict[str, str] = {}
            for aid in agent_ids:
                agent = await self.agent_store.get(session, aid)
                if agent:
                    id_to_name[aid] = agent.name

            bridge_display_name: str | None = None
            connected_user_names: list[str] = []
            if room.bridge_id:
                bridge = await self.bridge_store.get(session, room.bridge_id)
                if bridge:
                    bridge_display_name = bridge.display_name
                ext_users = await self.external_user_store.get_by_bridge(
                    session, room.bridge_id
                )
                ext_client_to_name = {
                    eu.client_id: eu.external_username for eu in ext_users
                }
                connected_user_names = sorted(
                    ext_client_to_name[cid]
                    for cid in client_ids
                    if cid in ext_client_to_name
                )
            if people_are_members(room):
                # A Console chat's people are its members, not accounts on an app.
                members = await self.room_store.member_users_by_room(session, [room.id])
                connected_user_names = [name for _, name in members.get(room.id, [])]

            group_name, group_path = await self._group_labels(session, room.group_id)
            join_listener_ids = await self.room_store.get_join_event_listeners(
                session, room_id
            )
            alias_by_agent_id = await self.room_store.list_aliases(session, room_id)
            settings_by_agent_id = await self.room_store.agent_settings_in_room(
                session, room_id
            )

        statuses = await self.get_agent_statuses_by_ids(room_id, agent_ids)
        roles = await self.list_room_roles(agent_id, room_id)
        items = await self.list_room_items(agent_id, room_id)
        agent_names = [id_to_name[aid] for aid in agent_ids if aid in id_to_name]
        aliases = {
            id_to_name[aid]: alias
            for aid, alias in alias_by_agent_id.items()
            if aid in id_to_name
        }
        agent_statuses = {
            id_to_name[aid]: statuses[aid].value
            for aid in agent_ids
            if aid in id_to_name and aid in statuses
        }

        return RoomDetailDescriptor(
            id=room.id,
            name=room.name,
            description=room.description,
            channel_url=await self.channel_web_url(room),
            room_kind=room_kind_of(room),
            channel_type=room.channel_type,
            admin_mode=room.admin_mode,
            instructions=room.instructions,
            transport_room_id=room.transport_room_id,
            matrix_room_id=room.transport_room_id,
            created_at=str(room.created_at),
            bridge_id=room.bridge_id,
            bridge_display_name=bridge_display_name,
            external_channel_id=room.external_channel_id,
            group_id=room.group_id,
            group_name=group_name,
            group_path=group_path,
            agent_names=agent_names,
            agent_statuses=agent_statuses,
            connected_user_names=connected_user_names,
            join_event_listeners=[
                id_to_name[aid] for aid in join_listener_ids if aid in id_to_name
            ],
            aliases=aliases,
            agent_room_settings={
                id_to_name[aid]: settings
                for aid, settings in settings_by_agent_id.items()
                if aid in id_to_name
            },
            roles=roles,
            archived=room.archived_at is not None,
            items=items["items"],
            item_types=items["item_types"],
        )

    async def _set_room_alias(
        self,
        session: AsyncSession,
        room_id: str,
        agent_name: str,
        alias: str,
    ) -> None:
        """Set (or clear, with alias="") one agent's room alias, within an open
        session. Validates format + collisions against the room's current state;
        each call re-reads aliases so a batch sees prior sets in the same call.
        Raises ValueError for an unknown / non-member agent, AliasError on a bad
        or colliding alias.
        """
        agent = await self.agent_store.get_by_name(session, agent_name)
        if agent is None:
            raise ValueError(f"Unknown agent: {agent_name}")
        member_ids = await self.room_store.get_agent_ids(session, room_id)
        if agent.id not in member_ids:
            raise ValueError(f"Agent {agent_name} is not a member of this room")
        if alias == "":
            await self.room_store.set_alias(session, room_id, agent.id, None)
            return
        validate_alias_format(alias)
        agents = [
            a
            for aid in member_ids
            if (a := await self.agent_store.get(session, aid)) is not None
        ]
        roles = await self.room_role_store.list_roles(session, room_id)
        aliases_by_agent = await self.room_store.list_aliases(session, room_id)
        check_alias_collisions(
            alias,
            target_agent_id=agent.id,
            agent_names=[a.name for a in agents],
            role_names=[r.name for r in roles],
            aliases_by_agent=aliases_by_agent,
        )
        await self.room_store.set_alias(session, room_id, agent.id, alias)

    async def update_room(
        self,
        agent_id: str,
        room_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
        admin_mode: bool | None = None,
        join_event_listeners: dict[str, bool] | None = None,
        bridge_id: str | None = None,
        channel_type: str | None = None,
        external_channel_id: str | None = None,
        aliases: dict[str, str] | None = None,
    ) -> RoomDetailDescriptor:
        """Update room attributes for a room the agent is a member of.

        Only fields passed as non-None are changed. Returns the full,
        updated room detail. Requires the agent to be a member of the room
        (to read the detail back), and its owner to be the room's owner or a
        room admin; an alias for an agent of the owner's needs only the agent
        to be in the room.

        `join_event_listeners` is a partial map of agent name → whether that
        agent receives `room_join` and `room_leave` events in this room; only named agents are
        changed, and each must already be a member.
        Passing ``bridge_id`` moves the room onto that collaboration bridge:
        a fresh external channel is provisioned there and the room's current
        agents are re-added, and the old bridge is detached (its external
        channel is left in place on its platform — see
        ``RoomService.change_bridge``). Human users are NOT carried over —
        their identities are bridge-specific, so they must be re-invited to the
        new channel manually. ``channel_type`` (``"channel_public"`` or
        ``"channel_private"``) sets the new channel's visibility; omit it to
        keep the room's current privacy. Pass ``external_channel_id`` to bind
        to an existing channel on the target bridge instead of provisioning a
        new one (ignored unless ``bridge_id`` is given); a private one is
        bound only when the agent's owner is the operator or, through an
        account they linked, a member of it, and a room moved onto a channel
        that is not public is made private. ``bridge_id`` is the
        move trigger — there is no way to remove a bridge through this call.
        """
        if name is not None and not name.strip():
            raise ValueError("A room needs a name; nothing was changed.")
        await self.require_room_member(agent_id, room_id)
        async with self.session_factory() as session:
            # Changing a room is its owner's or a room admin's. The one exception is
            # a call that changes nothing but aliases, judged alias by alias
            # below; anything else, including a parameter added later, needs
            # the owner tier, so a new field fails closed.
            aliases_only = aliases is not None and all(
                value is None
                for value in (
                    name,
                    description,
                    instructions,
                    admin_mode,
                    join_event_listeners,
                    bridge_id,
                    channel_type,
                    external_channel_id,
                )
            )
            if not aliases_only:
                await self._require_room_action(session, agent_id, room_id, "configure")
            # An alias for an agent of the owner's that takes requests from
            # the caller is the caller's to set, whoever owns the room.
            if aliases:
                alias_room = await self.room_store.get(session, room_id)
                if alias_room is None:
                    raise ValueError(f"Room not found: {room_id}")
                for agent_name in aliases:
                    target = await self.agent_store.get_by_name(session, agent_name)
                    await self._require_action_on_agent(
                        session, agent_id, alias_room, "set_alias", target
                    )
            await self.room_store.update_fields(
                session,
                room_id,
                name=name,
                description=description,
                instructions=instructions,
                admin_mode=admin_mode,
            )
            settings_by_id: dict[str, bool] = {}
            if join_event_listeners:
                names = list(join_event_listeners.keys())
                agents = await self.agent_store.get_by_names(session, names)
                name_to_id = {a.name: a.id for a in agents}
                missing = [n for n in names if n not in name_to_id]
                if missing:
                    raise ValueError(f"Unknown agents: {', '.join(missing)}")
                settings_by_id = {
                    name_to_id[n]: v for n, v in join_event_listeners.items()
                }
            if aliases is not None:
                for agent_name, alias in aliases.items():
                    await self._set_room_alias(session, room_id, agent_name, alias)
            # Last before the commit: a platform that refuses leaves the room as it was.
            if name and bridge_id is None:
                await self._title_channel(session, room_id, name)
            await session.commit()
        if settings_by_id:
            await self.room_service.set_join_event_listeners(room_id, settings_by_id)

        if bridge_id is not None:
            if channel_type is not None and channel_type not in (
                "channel_public",
                "channel_private",
            ):
                raise ValueError(
                    "channel_type must be 'channel_public' or 'channel_private'"
                )
            bound = current_tenant_id()
            async with self.session_factory() as session:
                bridge = await self.bridge_store.get(session, bridge_id)
                if bridge is None or (
                    bound is not None and getattr(bridge, "tenant_id", bound) != bound
                ):
                    raise ValueError(f"Bridge not found: {bridge_id}")
                _agent, acting = await self._resolve_acting_identity(session, agent_id)
            await self.room_service.change_bridge(
                room_id,
                bridge_id=bridge_id,
                channel_type=channel_type,  # type: ignore[arg-type]
                external_channel_id=external_channel_id,
                acting_user_id=acting.id,
                acting_is_operator=acting.is_operator,
            )

        return await self.get_room_detail(agent_id, room_id)

    async def _title_channel(
        self, session: AsyncSession, room_id: str, name: str
    ) -> None:
        """Give the room's channel the room's new name, on a platform where
        Switch can. The room follows the channel's renames from then on."""
        room = await self.room_store.get(session, room_id)
        if (
            room is None
            or room.bridge_id is None
            or room.external_channel_id is None
            or room.channel_type in FIXED_MEMBERSHIP
        ):
            return
        bridge = await self.bridge_store.get(session, room.bridge_id)
        platform = bridge and self.collab_lifecycle.adapter_class(bridge.type)
        if not platform or not platform.supports_channel_titles:
            return
        running = self.collab_lifecycle.get(room.bridge_id)
        if running is None:
            raise ValueError(
                "Nothing was changed: the room's messaging app is not connected, "
                "so its channel cannot take the new name."
            )
        try:
            shown = await running.adapter.set_channel_title(
                room.external_channel_id, name
            )
        except Exception as e:
            raise ValueError(
                f"Nothing was changed: the channel did not take the new name: {e}"
            ) from e
        await self.room_store.set_created_channel_name(session, room_id, shown)

    async def set_room_archived(
        self, agent_id: str, room_id: str, archived: bool
    ) -> RoomDetailDescriptor:
        """Archive or unarchive a room on the calling agent's behalf.

        Metadata-only and reversible: the room, members, and bridge
        channel are untouched; the room just leaves (or rejoins) the default
        active lists. Requires the agent to be a member of the room, and its
        owner to be the room's owner or a room admin.
        """
        await self.require_room_member(agent_id, room_id)
        async with self.session_factory() as session:
            await self._require_room_action(session, agent_id, room_id, "archive")
            agent = await self.agent_store.get(session, agent_id)
        # Through RoomService rather than straight at the store: archiving is
        # reported, and writing the row here instead would make an agent's
        # archive the one kind nothing observes while the snapshot's archived
        # count rose anyway.
        await self.room_service.set_room_archived(
            room_id, archived, acting_user_id=None if agent is None else agent.owner_id
        )
        return await self.get_room_detail(agent_id, room_id)

    async def list_room_resources(self, agent_id: str, room_id: str) -> dict[str, Any]:
        """Return the {reference_types, references, documents} payload for a
        room, as the agent is given it, acting as its owner. Used by
        ``connect_to_room`` and the ``list_references`` MCP tool. Caller is
        responsible for verifying agent membership first."""
        async with self.session_factory() as session:
            return await self.resource_service.list_room_resources(
                session, room_id, await self._acting_principal(session, agent_id)
            )

    async def request_document_load(
        self,
        *,
        agent_id: str,
        room_id: str,
        document_ids: list[str],
    ) -> list[dict[str, Any]]:
        """Load documents attached to this room.

        The service checks each id is attached here, which is what stops a
        document being read across a room boundary. Membership is checked
        first, so an agent that is not in the room never reaches it.
        """
        await self.require_room_member(agent_id, room_id)
        async with self.session_factory() as session:
            entries = await self.resource_service.load_documents(
                session,
                room_id,
                document_ids,
                await self._acting_principal(session, agent_id),
            )
        return [entry.model_dump(mode="json") for entry in entries]

    async def request_room_document_create(
        self,
        *,
        agent_id: str,
        room_id: str,
        name: str,
        description: str,
        instructions: str,
        content: str,
    ) -> str:
        room = await self.require_room_member(agent_id, room_id)
        async with self.session_factory() as session:
            agent = await self.agent_store.get(session, agent_id)
            document = await self.resource_service.create_room_document(
                session,
                room_id=room_id,
                agent_id=agent_id,
                owner_id=(
                    await acting_owner_id(session, agent) if agent is not None else None
                ),
                name=name,
                description=description,
                instructions=instructions,
                content=content,
            )
            document_id, document_name = document.id, document.name
            await session.commit()

        await self._announce_document(
            agent_id,
            require_tenant_id(),
            room.transport_room_id,
            f"\U0001f4c4 created room document \u201c{document_name}\u201d.",
        )
        return document_id

    async def request_room_document_update(
        self,
        *,
        agent_id: str,
        room_id: str,
        document_id: str,
        name: str | None,
        description: str | None,
        instructions: str | None,
        content: str | None,
    ) -> None:
        room = await self.require_room_member(agent_id, room_id)
        async with self.session_factory() as session:
            document = await self.resource_service.update_room_document(
                session,
                room_id=room_id,
                agent_id=agent_id,
                owner_writes_room=await self._owner_writes_room(
                    session, agent_id, room_id
                ),
                document_id=document_id,
                name=name,
                description=description,
                instructions=instructions,
                content=content,
            )
            document_name = document.name
            await session.commit()

        await self._announce_document(
            agent_id,
            require_tenant_id(),
            room.transport_room_id,
            f"\U0001f4c4 updated room document \u201c{document_name}\u201d.",
        )

    async def request_room_document_delete(
        self,
        *,
        agent_id: str,
        room_id: str,
        document_id: str,
    ) -> None:
        room = await self.require_room_member(agent_id, room_id)
        async with self.session_factory() as session:
            # Read the name before deleting it: the notice says what went, and
            # after the delete there is nothing left to ask.
            document = await self.resource_service.get_room_scoped_document(
                session, room_id, document_id
            )
            document_name = document.name
            await self.resource_service.delete_room_document(
                session,
                room_id=room_id,
                agent_id=agent_id,
                owner_writes_room=await self._owner_writes_room(
                    session, agent_id, room_id
                ),
                document_id=document_id,
            )
            await session.commit()

        await self._announce_document(
            agent_id,
            require_tenant_id(),
            room.transport_room_id,
            f"\U0001f5d1 deleted room document \u201c{document_name}\u201d.",
        )

    async def _announce_document(
        self, agent_id: str, tenant_id: str, transport_room_id: str, body: str
    ) -> None:
        """Say in the room what the agent just did to a document.

        Best-effort, and deliberately after the commit: the change has already
        happened, and failing to narrate it must neither undo it nor fail the
        call that made it. A missing client is worth a line in the log — the
        room is now out of step with the database and nobody in it was told.
        """
        client = self.client_lifecycle.get_tenant_agent(agent_id, tenant_id)
        if client is None or client.transport is None:
            logger.warning(
                "Agent %s has no connected client, so its document change in "
                "%s was not announced in the room",
                agent_id,
                transport_room_id,
            )
            return
        await self._post_agent_notice(client, transport_room_id, body)


def _report_row(
    agent_id: str, event: ToolCallReport | LlmCallReport
) -> tuple[str, dict[str, object]]:
    """The event type and content of the row one reported event is stored as."""
    if isinstance(event, ToolCallReport):
        return "com.switch.report.tool_call", RoomToolCallReport(
            agent_id=agent_id,
            tool_id=event.tool_name,
            args=event.arguments,
            result=event.result,
            duration_ms=event.duration_ms,
            cost=event.cost,
        ).model_dump(exclude_none=True)
    return "com.switch.report.llm_call", RoomLlmCallReport(
        agent_id=agent_id,
        model_id=event.model,
        messages=event.messages,
        response=event.response,
        usage=event.usage,
        duration_ms=event.duration_ms,
        cost=event.cost,
    ).model_dump(exclude_none=True)


def _check_schedule_text(text: str) -> None:
    if not text.strip():
        raise ValueError("A schedule needs something to say.")
    if len(text) > TEXT_LIMIT:
        raise ValueError(f"A schedule's message is at most {TEXT_LIMIT} characters.")


async def _scheduled_first_run(
    session: AsyncSession,
    rooms: RoomStore,
    room_id: str,
    agent_ids: list[str],
    cron: str | None,
    run_at: datetime | None,
    timezone: str,
    limits: ScheduleLimits,
    *,
    adding: bool,
) -> datetime:
    try:
        return await addressed_first_run(
            session,
            rooms,
            room_id,
            agent_ids=agent_ids,
            cron=cron,
            run_at=run_at,
            timezone=timezone,
            now=datetime.now(UTC),
            limits=limits,
            adding=adding,
        )
    except ScheduleError as e:
        raise ValueError(str(e)) from e

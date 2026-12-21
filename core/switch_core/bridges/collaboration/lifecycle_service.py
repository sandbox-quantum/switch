"""Every collaboration bridge: quiet in every process, listening in the one that holds it.

A bridge is a connection to a messaging platform. Two halves of it must run
once: listening to the platform (a socket, a poll) and relaying the bridge's
rooms out to it (the `WorkspaceConsumer`) with the session-activity drawings
beside it, or every event comes in, and every message goes out, once per
process. Those run in the one switch-core process that holds the bridge
(`ownership.py`, kind `BRIDGE_CONNECTIONS`). Every other process runs the
bridge quietly, without them, because requests that touch a platform (create a
channel, add an agent to one, answer a webhook or a button press) reach any
process.

Registering, editing and removing a bridge reach every process as a
`bridge.changed` signal (`bridge_signals.py`), so the holder applies an edit
made through another process, and a bridge removed anywhere stops everywhere.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from sqlalchemy import exc as sa_exc
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import messaging_platforms
from switch_core.archived_workspace import is_archived
from switch_core.bridges.collaboration import platforms
from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.error_kind import NETWORK_EXCEPTIONS
from switch_core.bridges.collaboration.inbound_limits import InboundLimits
from switch_core.bridges.collaboration.ingress import CallbackEndpoint, CallbackIngress
from switch_core.bridges.collaboration.models import (
    BridgeConnectionConfig,
    BridgeCredentialError,
    BridgeNotRunning,
    BridgeOperationError,
    BridgeStartRefused,
    FailureReason,
)
from switch_core.bridges.collaboration.webhooks import (
    BridgeWebhookTarget,
    WebhookBridgeArchived,
    WebhookBridgeStopped,
    WebhookBridgeUnknown,
    webhook_url,
)
from switch_core.clients.actor import Actor
from switch_core.clients.client_factory import ClientFactory
from switch_core.clients.workspace_consumer import (
    WorkspaceConsumer,
    WorkspaceConsumerConfig,
)
from switch_core.config import SwitchConfig
from switch_core.db.audit import AuditAction
from switch_core.db.models import (
    AuditEvent,
    CollaborationBridge,
    MessagingInstall,
    OwnershipLease,
    TenantMember,
    User,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.bridge_message_map_store import BridgeMessageMapStore
from switch_core.db.stores.channel_connection_notice_store import (
    ChannelConnectionNoticeStore,
)
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.delivery_cursor_store import DeliveryCursorStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.tenant_lookup import all_tenant_ids, tenant_of_collaboration_bridge
from switch_core.deeplinks import gateway_url_warning
from switch_core.gateway.invite_mail import PlainNoticeMailer
from switch_core.outbound import OutboundURLRefused
from switch_core.provisioning import Provisioning
from switch_core.telemetry import TelemetryService, emit_safely
from switch_core.telemetry.ages import age_days, seconds_since
from switch_core.telemetry.attribution import Attribution, current_attribution
from switch_core.telemetry.deployment import (
    CONNECTOR_ADDED_PREFIX,
    claim_milestone,
    milestone_claimed,
    seconds_since_install,
)
from switch_core.telemetry.milestones import reach
from switch_core.telemetry.service import emit_safely_as
from switch_core.telemetry.snapshot import normalise_platform
from switch_core.tenant_context import current_tenant_id, no_tenant
from switch_core.transport.cursors import ConsumerCursors, CursorWriter
from switch_core.trust.client import NullTrustClient, TrustClient

if TYPE_CHECKING:
    from switch_core.bridges.agent.protocol.agent_connections import (
        AgentConnectionRegistry,
    )
    from switch_core.bridges.collaboration.bridge_signals import BridgeSignals
    from switch_core.clients.client_lifecycle_service import ClientLifecycleService
    from switch_core.ownership import Fence, Ownership
    from switch_core.room_service import RoomService
    from switch_core.session_activity.listener import AgentSessionActivityListener
    from switch_core.session_activity.service import AgentSessionActivityService

logger = logging.getLogger(__name__)

# How long a bridge being stopped waits for its workspace consumer to finish
# the message in hand. The transport gives it as long, then cancels the rest.
STOP_GRACE_SECONDS = 5.0

# The kind of owned work a bridge's platform connection is (`ownership.py`),
# keyed by bridge id.
BRIDGE_CONNECTIONS = "bridge"


# What a running bridge writes into its own config as it learns it from
# traffic (`_persist_service_url`, `_persist_channel_team`). Not an edit: the
# copy that learned it already uses it, and any other reads it on its next
# start or learns it from traffic itself.
_LEARNED_CONFIG_KEYS = frozenset({"service_url", "channel_teams"})


def _log_refusal(bridge_id: str, exc: BridgeStartRefused, *, holder: bool) -> None:
    """Say why a bridge was refused, at the level it deserves.

    An error once, from the process that holds the bridge, when it is first
    refused from a version of its row; a quiet copy elsewhere refused for the
    same reason says so as a warning; and a start skipped because it was
    refused before (`_RefusedBefore`) only at debug, so a bridge that cannot
    start is one line per holder rather than a stack trace per hand-over.
    """
    if isinstance(exc, _RefusedBefore):
        logger.debug("Collaboration bridge %s not started: %s", bridge_id, exc)
    elif holder:
        logger.error(
            "Collaboration bridge %s cannot start: %s. It is not tried again "
            "here until it is edited or restarted.",
            bridge_id,
            exc,
        )
    else:
        logger.warning(
            "Collaboration bridge %s cannot start here: %s. The process "
            "holding it reports the failure.",
            bridge_id,
            exc,
        )


class AdapterStateNotSaved(RuntimeError):
    """An adapter's state was not saved: the adapter is a quiet copy, was
    stopped or rebuilt since, or the bridge's lease is no longer this
    process's under the hold the adapter was started with, so another
    process may hold it and be saving its own."""


class BridgeWorkspaceArchived(ValueError):
    """A bridge not started because its workspace is archived. Not a failed
    attempt: it starts again, from the same row, once the workspace is
    restored. A new bridge refused this way is not kept, as any refused at
    its first start is."""


class _RefusedBefore(BridgeStartRefused):
    """A start not attempted, because a guard refused this bridge here before
    from the same version of its row.

    A refusal (a host that no longer resolves, a workspace that is not the
    tenant's) does not fix itself, and nothing changed since: trying again at
    every hand-over only logged the same failure, with a stack trace, from
    every process, for as long as the row stayed. Edited or restarted, the
    bridge is tried again.
    """


def _started_from(bridge: CollaborationBridge) -> str:
    """What a running bridge was built from, as one value: an edit made by
    another process changes it, and a re-check that finds it changed restarts
    the bridge here."""
    config = {
        key: value
        for key, value in (bridge.connection_config or {}).items()
        if key not in _LEARNED_CONFIG_KEYS
    }
    return hashlib.sha256(
        json.dumps(
            [bridge.type, bridge.display_name, config],
            sort_keys=True,
            default=str,
        ).encode()
    ).hexdigest()


# Waits before each try at a bridge that crashed on a passing failure: doubling
# from the first, then the last one for as long as it keeps failing.
CRASH_RETRY_DELAYS = (5.0, 15.0, 60.0, 300.0)


def _is_passing(exc: BaseException, reason: FailureReason) -> bool:
    """A failure worth trying the bridge again for without anyone acting.

    The network, or Switch's own database being briefly out of connections or
    unreachable. A refusal, rejected credentials or a bad config stays down
    until someone edits or restarts the bridge: trying it again would fail the
    same way, forever.
    """
    if isinstance(exc, BridgeStartRefused):
        return False
    return reason == "network" or isinstance(
        exc, sa_exc.TimeoutError | sa_exc.OperationalError | sa_exc.InterfaceError
    )


def _failure_reason(
    exc: BaseException, adapter_cls: type[PlatformAdapter] | None
) -> FailureReason:
    """An enumerated reason for a bridge failure.

    Not the exception's message, which routinely carries a workspace name or a
    token fragment. Classified by type, and — where a library folds several
    outcomes into one exception class — by what the exception itself carries.
    Never by matching words in the class name: "SlackApiError" contains "api",
    which reads a revoked token as a platform fault.

    The bridge's adapter is asked first, because what a platform SDK's
    exceptions mean is that platform's knowledge. `adapter_cls` is None for a
    bridge whose type is no longer registered; only the shared rules apply.

    `KeyError` and `sqlalchemy.exc.DBAPIError` are deliberately left
    unclassified and fall through to `unknown`. A `KeyError` here is adapter
    code reading a platform payload whose shape changed — a bug in Switch, not
    a value the operator typed into their connection config. A `DBAPIError` is
    Switch's own database, not the messaging platform.
    """
    if isinstance(exc, BridgeCredentialError):
        return "auth_failed"

    if adapter_cls is not None:
        # Guarded because this runs while a bridge failure is being reported:
        # a classifier that raised would replace the bridge's own exception
        # with its own and take the failure event with it.
        try:
            claimed = adapter_cls.classify_failure(exc)
        except Exception:
            logger.exception(
                "%s.classify_failure raised; classifying with the shared rules",
                adapter_cls.__name__,
            )
            claimed = None
        if claimed is not None:
            return claimed

    if isinstance(exc, NETWORK_EXCEPTIONS):
        return "network"

    if isinstance(exc, BridgeOperationError):
        return "platform_error"

    if isinstance(exc, ValueError):
        return "config_invalid"

    return "unknown"


def _workspace_consumer_localpart(bridge_type: str, display_name: str) -> str:
    """The localpart for a messaging app's own client.

    The random tail is what makes disconnecting and reconnecting work. The
    readable part is derived from the app's type and name, which an operator is
    free to reuse, and ids are stable handles that existing history points at.
    A fresh name each time keeps a reconnection from colliding with an id the
    last connection already issued.
    """
    safe_name = re.sub(r"[^a-z0-9._=-]", "-", display_name.lower())[:16]
    return f"switch-bridge-{bridge_type}-{safe_name}-{uuid4().hex[:8]}"


class BridgeClaimConflict(ValueError):
    """A bridge would claim a host resource or platform workspace another holds."""


class BridgeStartGuard(Protocol):
    """Asked before a bridge starts whether it may; raises `BridgeStartRefused`."""

    async def __call__(
        self,
        *,
        bridge_id: str,
        tenant_id: str,
        bridge_type: str,
        connection_config: Mapping[str, object],
    ) -> None: ...


class CollaborationBridgeLifecycleService:
    # See RoomService: a test may assemble this without `__init__`.
    _telemetry: TelemetryService | None = None
    _trust_client: TrustClient = NullTrustClient()
    _connect_failures: dict[str, int] = {}
    _bridge_facts: dict[str, tuple[str, object]] = {}
    _preconfigured: set[str] = set()
    _connected: set[str] = set()
    _mailer: PlainNoticeMailer | None = None
    UNINSTALL_PURGE_GRACE_DAYS: int = 30

    def __init__(
        self,
        *,
        bridge_store: CollaborationBridgeStore,
        external_user_store: ExternalUserStore,
        bridge_message_map_store: BridgeMessageMapStore,
        room_store: RoomStore,
        agent_store: AgentStore,
        client_store: ClientStore,
        client_lifecycle: ClientLifecycleService,
        room_service: RoomService,
        provisioning: Provisioning,
        session_factory: async_sessionmaker[AsyncSession],
        config: SwitchConfig,
        client_factory: ClientFactory,
        session_activity_listener: AgentSessionActivityListener,
        session_activity_service: AgentSessionActivityService,
        connections: AgentConnectionRegistry,
        ownership: Ownership,
        cursor_writer: CursorWriter,
        telemetry: TelemetryService | None = None,
        trust_client: TrustClient = NullTrustClient(),
        mailer: PlainNoticeMailer | None = None,
    ) -> None:
        self._bridge_store = bridge_store
        self._mailer = mailer
        self._cursor_writer = cursor_writer
        self._cursor_store = DeliveryCursorStore()
        self._owned = ownership.kind(
            BRIDGE_CONNECTIONS, start=self._take_over, stop=self._hand_over
        )
        self._signals: BridgeSignals | None = None
        # The running bridges' workspace consumers, here only where this
        # process holds the bridge, with the cursors each runs under.
        self._workspace_consumers: dict[str, WorkspaceConsumer] = {}
        self._workspace_cursors: dict[str, ConsumerCursors] = {}
        # What each running bridge was started from (`_started_from`).
        self._started_rows: dict[str, str] = {}
        # Rows a running bridge here is writing into its own config as an edit
        # (`_write_default_team`), as `_started_from` will read them once
        # committed: a re-check that reads one before the write has recorded
        # it as started from restarts nothing.
        self._rows_being_written: dict[str, str] = {}
        # Quiet copies being started in the background after a hand-over.
        self._quiet_starts: dict[str, asyncio.Task[None]] = {}
        # One start or stop of a bridge at a time. A bridge is started and
        # stopped from several places that interleave: the ownership taking
        # it over or handing it on, an edit made here or announced from
        # another process, a quiet copy starting in the background. Two
        # starts at once would build two adapters, and the one overwritten
        # would go on listening with nothing left to stop it.
        self._bridge_locks: dict[str, asyncio.Lock] = {}
        # Every read of the bridges' rows takes a stamp as it begins, and so
        # does every register, restart and remove made here. What runs here
        # for a bridge was settled by the newest of those that has acted on
        # it (`_stamped`); an older read that finishes later leaves it alone,
        # whatever order they finish in.
        self._stamps = 0
        self._stamped: dict[str, int] = {}
        # Why the last take-over of each bridge failed to start it, for
        # `register` to raise: the ownership logs the failure and goes on.
        self._failed_take_overs: dict[str, Exception] = {}
        # When each bridge taken over here last ran elsewhere
        # (`Fence.unheld_since`), for its start to read back what was said
        # while no process listened.
        self._read_back_from: dict[str, datetime] = {}
        # The version of its row (`_started_from`) each bridge a start guard
        # refused here was read from: not tried again here until it changes,
        # or the bridge is restarted (`_RefusedBefore`).
        self._refused_rows: dict[str, str] = {}
        # A pending try at each bridge that crashed on a passing failure, and
        # how many tries in a row it has had (`_retry_after_crash`).
        self._crash_retries: dict[str, asyncio.Task[None]] = {}
        self._crash_retry_count: dict[str, int] = {}
        self._external_user_store = external_user_store
        self._bridge_message_map_store = bridge_message_map_store
        self._room_store = room_store
        self._agent_store = agent_store
        self._client_store = client_store
        self._client_lifecycle = client_lifecycle
        self._telemetry = telemetry
        self._trust_client = trust_client
        self._room_service = room_service
        self._provisioning = provisioning
        self._session_factory = session_factory
        self._config = config
        self._client_factory = client_factory
        self._session_activity_listener = session_activity_listener
        self._session_activity_service = session_activity_service
        self._connections = connections
        self._bridge_starting_listeners: list[Callable[[PlatformAdapter], None]] = []
        self._bridge_start_guards: list[BridgeStartGuard] = [
            self._refuse_disallowed_urls
        ]

        self._adapter_registry: dict[str, type[PlatformAdapter]] = {}
        self._config_registry: dict[str, type[BridgeConnectionConfig]] = {}
        # Platforms this build ships but this deployment's feature flags do
        # not offer: each one's name and the flags that would.
        self._unoffered: dict[str, tuple[str, frozenset[str]]] = {}
        self._bridges: dict[str, CollaborationCore] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # How many times each bridge has failed to come up since this
        # process started. See `_note_connect_failure`.
        self._connect_failures: dict[str, int] = {}
        # bridge_id -> a monotonic reading taken when its connect attempt
        # began. Spans `start()` and the task it schedules, because those are
        # two halves of one attempt from the operator's side. See
        # `_connect_duration_ms`.
        self._connect_started: dict[str, float] = {}
        # Read off the row at start, so reporting never depends on what the
        # CollaborationCore exposes.
        self._bridge_facts: dict[str, tuple[str, object]] = {}
        # Each started bridge's display name, so an alert can say which one died.
        self._bridge_names: dict[str, str] = {}
        # Each bridge's tenant, kept from its row so the tenant's other bridges
        # can be told once it is gone, even if its copy here never started.
        self._bridge_tenants: dict[str, str] = {}
        # Bridges the deployment's setup step registered rather than a person,
        # read off the row at start like `_bridge_facts`. Onboarding telemetry
        # leaves these out: a bundled connector coming up is a deployment
        # booting, not someone connecting their platform.
        self._preconfigured: set[str] = set()
        # How each bridge was connected and by whom (`_who_connected`).
        self._connected_by: dict[str, tuple[str, str | None]] = {}
        # Reached the platform, as opposed to merely started.
        self._connected: set[str] = set()
        # bridge_id -> the host resource it holds exclusively while running
        # (see PlatformAdapter.exclusive_resource). Lets a second
        # claimant be refused by name instead of failing on the resource.
        self._held_resources: dict[str, str] = {}
        # bridge_id -> the platform workspace it connects while running (see
        # PlatformAdapter.claimed_workspace). Only for the warning below:
        # registration refuses a second claim, but rows predating that check
        # still start.
        self._running_workspaces: dict[str, str] = {}
        # Pairs of bridges already reported as sharing a workspace, so a
        # deliberate share (one Slack workspace behind several tenants) is
        # said once per process rather than on every start.
        self._shared_workspaces_said: set[tuple[str, str, str]] = set()
        # Resources the deployment itself holds and no bridge may, with who
        # holds them — the distributed Telegram app's bot, for one.
        self._reserved_resources: dict[str, str] = {}
        # Started and not deliberately stopped. A crash removes a bridge from
        # `_bridges` and leaves it here, which is what makes "configured but no
        # longer running" answerable.
        self._started: set[str] = set()
        # Every platform a bridge has been started for in this process, never
        # removed. `running_by_platform` reports zero for each, so a platform's
        # series survives its last bridge being stopped rather than ending —
        # see the note there on why an absent series is the worst answer.
        self._platforms_seen: set[str] = set()
        # The adapter class of each running bridge, so a bridge that crashes
        # after it started has its failure read by its own platform's rules.
        self._running_adapter_classes: dict[str, type[PlatformAdapter]] = {}
        # The one listener every bridge that gets called back shares, and each
        # running bridge's place on it. Owned here rather than by an adapter
        # because the port is the process's, not a bridge's: two Mattermost
        # bridges are ordinary, and a listener each would be a port and an
        # ingress rule each. Constructed unconditionally and bound by nobody —
        # it binds when a bridge first asks to be served.
        self._callback_ingress = CallbackIngress(
            host=config.collaboration_callback_host,
            port=config.collaboration_callback_port,
            keyring=config.keyring,
        )
        self._callback_endpoints: dict[str, CallbackEndpoint] = {}
        # Serialises registration. The exclusivity check reads the stored
        # bridges and the winner is not written until several awaits later,
        # so two concurrent registrations would both see a free resource and
        # both take it — the very collision the check exists to refuse.
        #
        # A process-wide lock guards only this process's registrations. Two
        # processes registering a conflicting bridge at the same moment are
        # not kept apart by it; that needs a database constraint, as the
        # single-default bridge invariant has.
        self._register_lock = asyncio.Lock()

    def use_signals(self, signals: BridgeSignals) -> None:
        """Where a bridge registered, edited or removed here is announced, so
        every other process applies it to its own copy (`bridge_signals.py`)."""
        self._signals = signals

    def _announce(self, bridge_id: str) -> None:
        if self._signals is not None:
            self._signals.changed(bridge_id)

    def _announce_restart(self, bridge_id: str) -> None:
        if self._signals is not None:
            self._signals.restarted(bridge_id)

    def register_adapter(
        self,
        bridge_type: str,
        adapter_cls: type[PlatformAdapter],
        config_cls: type[BridgeConnectionConfig],
    ) -> None:
        """Make a messaging platform available, under `bridge_type` as its key.

        The one line a new platform adds. What the adapter declares about
        itself — its name, docs page, icon — is published to
        `messaging_platforms` here, which is where telemetry, the gateway and
        the session renderers read it from.

        An adapter that cannot edit a sent message (`edits_messages` False)
        but sets a flag whose behaviour needs an edit or a removal is refused
        here, rather than left to fail on the platform message by message.
        """
        if not adapter_cls.edits_messages:
            needs_edits = [
                flag
                for flag in (
                    "redraws_for_elapsed_time",
                    "removes_finished_status",
                    "removes_cleared_attention",
                    # Declared only by the adapters that remove answered cards.
                    "removes_answered_cards",
                )
                if getattr(adapter_cls, flag, False)
            ]
            if needs_edits:
                raise ValueError(
                    f"{adapter_cls.__name__} cannot edit or remove a sent message "
                    f"(edits_messages is False) but sets {', '.join(needs_edits)}, "
                    "which only work on a message that can be."
                )
        messaging_platforms.register(adapter_cls.describe(bridge_type))
        self._adapter_registry[bridge_type] = adapter_cls
        self._config_registry[bridge_type] = config_cls
        self._unoffered.pop(bridge_type, None)

    def register_unoffered(
        self, bridge_type: str, display_name: str, flags: frozenset[str]
    ) -> None:
        """Note a platform this build ships that the deployment does not
        offer, so a stored bridge of it is refused, and shown, with the reason
        rather than as an unknown type."""
        if bridge_type in self._adapter_registry:
            raise ValueError(f"Bridge type {bridge_type!r} is registered")
        self._unoffered[bridge_type] = (display_name, flags)

    def shared_claim_attention(self, bridge_id: str) -> str | None:
        """What a workspace admin is told while this running bridge and
        another connect the same workspace on a platform where that is always
        a mistake (`PlatformAdapter.shared_claim_is_a_fault`), else None. The
        other bridge may be another tenant's, so it is not named."""
        adapter_cls = self._running_adapter_classes.get(bridge_id)
        workspace = self._running_workspaces.get(bridge_id)
        if adapter_cls is None or workspace is None:
            return None
        if not adapter_cls.shared_claim_is_a_fault:
            return None
        if not any(
            held == workspace and other_id != bridge_id
            for other_id, held in self._running_workspaces.items()
        ):
            return None
        return (
            f"Another Switch connection uses this same {adapter_cls.display_name} "
            "bot, so every message reaches both and agents may answer twice. "
            "Give this connection a bot of its own."
        )

    def unoffered_platform(self, bridge_type: str) -> str | None:
        """The name of the platform `bridge_type` is when this build ships it
        and the deployment does not offer it, else None."""
        unoffered = self._unoffered.get(bridge_type)
        return None if unoffered is None else unoffered[0]

    async def webhook_target(self, bridge_id: str) -> BridgeWebhookTarget:
        """The running bridge that receives webhooks at `bridge_id`'s address.

        Here rather than in the webhook route because the bridge's tenant is
        not known until it is looked up by id, which is the exempt read this
        service already makes to start a bridge. The row is then re-read scoped
        to that tenant, so a wrong answer is a miss rather than a cross-tenant
        read.
        """
        tenant_id = await tenant_of_collaboration_bridge(
            self._session_factory, bridge_id
        )
        if tenant_id is None:
            raise WebhookBridgeUnknown(f"no bridge {bridge_id}")
        async with tenant_session(self._session_factory, tenant_id) as session:
            bridge = await self._bridge_store.get(session, bridge_id)
            archived = await is_archived(session, tenant_id)
        if bridge is None:
            raise WebhookBridgeUnknown(f"no bridge {bridge_id} in its tenant")
        adapter_cls = self._adapter_registry.get(bridge.type)
        if adapter_cls is None or not adapter_cls.receives_webhooks:
            raise WebhookBridgeUnknown(
                f"bridge {bridge_id} is on {bridge.type}, which takes no webhooks"
            )
        adapter = self.get_adapter(bridge_id)
        if adapter is None:
            if archived:
                raise WebhookBridgeArchived(
                    f"{bridge.type} bridge {bridge_id} is in an archived workspace"
                )
            raise WebhookBridgeStopped(
                f"{bridge.type} bridge {bridge_id} is not running"
            )
        return BridgeWebhookTarget(
            tenant_id=tenant_id,
            bridge_id=bridge_id,
            bridge_type=bridge.type,
            adapter=adapter,
        )

    def receives_webhooks(self, bridge_type: str) -> bool:
        """Whether this platform's connections receive events on an address of
        their own. False for a type nobody registered."""
        adapter_cls = self._adapter_registry.get(bridge_type)
        return adapter_cls is not None and adapter_cls.receives_webhooks

    def webhook_url(self, bridge_id: str, bridge_type: str) -> str | None:
        """The address to give the platform for this connection's events, or
        None where it takes none or the public origin is not configured."""
        if not self.receives_webhooks(bridge_type):
            return None
        return webhook_url(self._config.messaging_public_url, bridge_id)

    def adapter_class(self, bridge_type: str) -> type[PlatformAdapter] | None:
        """The adapter registered for `bridge_type`, or None."""
        return self._adapter_registry.get(bridge_type)

    def get_registered_types(self) -> list[str]:
        return list(self._adapter_registry.keys())

    def is_connected(self, bridge_id: str) -> bool:
        """Whether a bridge's adapter has finished starting and is serving.

        A bridge is registered as running the moment it is started, well
        before its adapter has loaded what it needs to handle traffic; an event
        handed to it in that window is acknowledged and lost. Whoever delivers
        platform traffic asks this, and tells the platform to try again until
        it is true.
        """
        return bridge_id in self._connected

    async def forget_human(
        self, bridge_id: str, external_user_id: str, transport_user_id: str
    ) -> None:
        """Tell a bridge that one of its people was erased: a running one
        drops them from memory and forgets them on its platform side. One not
        running here has nothing in memory, and loads from the database when
        it starts, but its platform side may still keep them
        (`keeps_people_on_platform`): an adapter built from its row, never
        started, forgets them there. Raises when that can't be done."""
        bridge = self.get(bridge_id)
        if bridge is not None:
            await bridge.forget_human(external_user_id, transport_user_id)
            return
        if bridge_id in self._bridges:
            raise ValueError(f"Bridge not found: {bridge_id}")
        await self._forget_off_bridge(bridge_id, external_user_id)

    async def _forget_off_bridge(self, bridge_id: str, external_user_id: str) -> None:
        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            row = await self._bridge_store.get(session, bridge_id)
        if row is None:
            logger.warning(
                "Bridge %s no longer exists, so an erased identity was not "
                "forgotten on its platform side",
                bridge_id,
            )
            return
        adapter_cls = self._adapter_registry.get(row.type)
        config_cls = self._config_registry.get(row.type)
        if adapter_cls is None or config_cls is None:
            shipped = platforms.shipped_adapter(row.type)
            if shipped is None:
                raise ValueError(f"Unknown bridge type: {row.type}")
            if shipped.keeps_people_on_platform:
                raise RuntimeError(
                    f"Bridge {bridge_id} is on {row.type}, which this server "
                    "doesn't offer, so the identity could not be forgotten on its "
                    "platform side"
                )
            logger.info(
                "Bridge %s is on %s, which this server doesn't offer; its "
                "platform side keeps nothing about an erased identity to forget",
                bridge_id,
                row.type,
            )
            return
        if not adapter_cls.keeps_people_on_platform:
            return
        logger.info(
            "Bridge %s is not running in this process; forgetting an erased "
            "identity on its platform side without it",
            bridge_id,
        )
        adapter = adapter_cls(  # type: ignore[call-arg]
            config=config_cls.model_validate(row.connection_config or {})
        )
        adapter.set_listening(False)
        adapter.set_tenant_id(tenant_id)
        adapter.set_bridge_id(bridge_id)
        adapter.set_outbound_policy(self._config.outbound_policy)
        for listener in self._bridge_starting_listeners:
            listener(adapter)
        await adapter.forget_person(external_user_id)

    def get_adapter(self, bridge_id: str) -> PlatformAdapter | None:
        """The live adapter for a running bridge, if it is the bound tenant's,
        or None if it isn't running.

        Used to ask a platform for a channel deeplink without the caller having
        to know the platform specifics."""
        bridge = self.get(bridge_id)
        return bridge.adapter if bridge is not None else None

    def add_bridge_starting_listener(
        self, listener: Callable[[PlatformAdapter], None]
    ) -> None:
        """Be handed each bridge's adapter as it starts, before it runs, and
        each adapter built only to forget an erased person (`forget_human`).

        For whatever the adapter needs from outside itself before its first
        move — a bridge on a shared connection is given that connection here,
        so it can reach its platform from the start. Called synchronously, and
        with no await between the call and the bridge joining `iter_adapters`,
        so a listener that also walks the running bridges misses none.
        """
        self._bridge_starting_listeners.append(listener)

    def add_bridge_start_guard(self, guard: BridgeStartGuard) -> None:
        """Be asked before each bridge starts whether it may, and refuse by raising.

        For a condition outside the bridge's own config — whether whatever it
        claims to serve is really this tenant's. Awaited before the adapter is
        built, so a refused bridge runs nothing, and on an edit before the new
        config is stored. A guard raises `BridgeStartRefused`.
        """
        self._bridge_start_guards.append(guard)

    async def check_outbound_urls(
        self, bridge_type: str, connection_config: Mapping[str, object]
    ) -> None:
        """Raise `OutboundURLRefused` if the config names a URL Switch may not reach."""
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            return
        policy = self._config.outbound_policy
        for url in adapter_cls.outbound_urls(dict(connection_config)):
            await policy.check_url(url)

    async def _refuse_disallowed_urls(
        self,
        *,
        bridge_id: str,
        tenant_id: str,
        bridge_type: str,
        connection_config: Mapping[str, object],
    ) -> None:
        """Start guard: re-checked at every start and edit, because what a
        hostname resolves to can change after the bridge was registered."""
        try:
            await self.check_outbound_urls(bridge_type, connection_config)
        except OutboundURLRefused as exc:
            raise BridgeStartRefused(f"Bridge {bridge_id}: {exc}") from exc

    async def check_start_guards(
        self,
        *,
        bridge_id: str,
        tenant_id: str,
        bridge_type: str,
        connection_config: Mapping[str, object],
    ) -> None:
        """Raise `BridgeStartRefused` unless every guard lets this bridge start."""
        for guard in self._bridge_start_guards:
            await guard(
                bridge_id=bridge_id,
                tenant_id=tenant_id,
                bridge_type=bridge_type,
                connection_config=connection_config,
            )

    async def check_config_edit(
        self,
        *,
        bridge_id: str,
        bridge_type: str,
        current: Mapping[str, object],
        connection_config: Mapping[str, object],
    ) -> None:
        """Ask the running bridge whether an edit of its settings is sound.

        See `PlatformAdapter.check_config_edit`. A bridge on an app the
        deployment owns (one whose adapter limits what is editable) checks
        with the platform, and cannot until it has finished starting, so the
        edit is refused with `BridgeNotRunning` rather than stored unchecked. Any other
        bridge's edit goes through on its validation alone.
        """
        adapter = self.get_adapter(bridge_id)
        if adapter is None or not self.is_connected(bridge_id):
            if self.editable_config_keys(bridge_type, current) is not None:
                raise BridgeNotRunning(
                    "The messaging app is not running, so Switch cannot check this "
                    "change with the platform; try again in a moment."
                )
            return
        await adapter.check_config_edit(connection_config)

    def iter_adapters(self) -> Iterator[PlatformAdapter]:
        """The live adapter of every running bridge, as a snapshot.

        Platform-agnostic on purpose: a caller narrows with `isinstance` to the
        capability it wants (e.g. `SupportsSharedConnection`) rather than this
        exposing anything platform-specific.

        Snapshotted so a caller may await between adapters — a runtime install
        mutating `_bridges` mid-iteration would otherwise raise `dictionary
        changed size during iteration`."""
        for bridge in list(self._bridges.values()):
            yield bridge.adapter

    def supports_channel_creation(self, bridge_type: str) -> bool:
        """Whether this platform can create a channel from Switch at all.

        Answered from the registered adapter *class*, so it holds for a bridge
        that is stopped and for a type nobody has registered a connection for
        yet — both moments where an operator needs the answer. An unknown type
        is reported as capable: the registration that follows rejects it by
        name, which is a better error than a capability claim about a platform
        Switch does not have."""
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            return True
        return adapter_cls.supports_channel_creation

    def editable_config_keys(
        self, bridge_type: str, connection_config: Mapping[str, object]
    ) -> frozenset[str] | None:
        """Which of a bridge's connection settings may be edited, or None for all.

        The adapter class decides — see `PlatformAdapter.editable_config_keys`.
        An unknown type has no adapter to ask and leaves everything to the
        validation that rejects it by name.
        """
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            return None
        return adapter_cls.editable_config_keys(connection_config)

    def channel_creation_blocker(
        self, bridge_type: str, connection_config: Mapping[str, object]
    ) -> str | None:
        """Why a bridge cannot create a channel yet, though its platform can
        and an admin allows it; None when nothing is missing.

        The adapter class decides — see `PlatformAdapter.channel_creation_blocker`.
        An unknown type has no adapter to ask, and is reported as missing
        nothing, as `supports_channel_creation` reports it capable.
        """
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            return None
        return adapter_cls.channel_creation_blocker(connection_config)

    def supports_private_channels(self, bridge_type: str) -> bool:
        """Whether this platform can make a private channel for a new room.

        Read from the adapter class, like `supports_channel_creation`. An
        unknown type is reported as capable, for the same reason."""
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            return True
        return (
            adapter_cls.supports_channel_creation
            and adapter_cls.supports_private_channels
        )

    def adds_creator_to_public_channel(self, bridge_type: str) -> bool:
        """Whether a new public channel on this platform has the person asking
        for it put in it, when they have a confirmed linked account there.

        Read from the adapter class, like `supports_private_channels`."""
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            return False
        return (
            adapter_cls.supports_channel_creation
            and adapter_cls.adds_creator_to_public_channel
        )

    def supports_directory_search(self, bridge_type: str) -> bool:
        """Whether this platform has a user directory Switch can search.

        Read from the adapter class for the same reason as
        `supports_channel_creation`: the answer decides whether to even offer
        someone the "which account is you" step while connecting, which is
        before any connection exists. An unknown type is reported as
        searchable — registration rejects it by name a moment later, which is a
        better error than a capability claim about a platform Switch does not
        have.
        """
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            return True
        return adapter_cls.supports_directory_search

    def typed_commands(
        self, bridge_type: str, connection_config: Mapping[str, object]
    ) -> dict[str, str]:
        """The commands a person is told to type, spelled for this platform,
        with `{agent}` and `{code}` where the caller fills in the argument.
        See `PlatformAdapter.typed_command`."""
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            raise ValueError(
                f"No adapter is registered for bridge type {bridge_type!r}"
            )
        return {
            "invite-agent": adapter_cls.typed_command(
                "invite-agent", "@{agent}", connection_config
            ),
            "link-account": adapter_cls.typed_command(
                "link-account", "{code}", connection_config
            ),
        }

    def directory_search_hint(self, bridge_id: str, bridge_type: str) -> str:
        """What a bridge's account search can find a person by, as its
        placeholder: the running adapter's own answer, which can depend on
        what the connection was granted, else the platform's."""
        adapter = self.get_adapter(bridge_id)
        if adapter is not None:
            return adapter.account_search_hint()
        adapter_cls = self._adapter_registry.get(bridge_type) or PlatformAdapter
        return adapter_cls.directory_search_hint

    def link_code_instructions(
        self, bridge_type: str, connection_config: Mapping[str, object], code: str
    ) -> str:
        """How to post a link code on this platform. See
        `PlatformAdapter.link_code_instructions`."""
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            raise ValueError(
                f"No adapter is registered for bridge type {bridge_type!r}"
            )
        return adapter_cls.link_code_instructions(code, connection_config)

    def renders_custom_url_schemes(self, bridge_type: str) -> bool:
        """Whether this platform makes a `switchdash://` link clickable.

        Decides whether the "Open in Switch Console" deeplink is rewritten to
        the gateway's https redirect. The redirect exists for platforms that
        linkify only http(s) — a hop through the browser that lands in the same
        place, but a hop. A platform that renders the scheme should be handed
        the real link.

        Read from the adapter class for the same reason as
        `supports_channel_creation`. An unknown type is reported as rendering
        it, matching the base class default.
        """
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            return True
        return adapter_cls.renders_custom_url_schemes

    def file_relay_gap(self, bridge_type: str) -> str | None:
        """The platform's name when a file an agent sends reaches it as a
        notice rather than a file (`PlatformAdapter.relays_files`); None when
        it relays files.

        Read from the adapter class, like `renders_custom_url_schemes`. An
        unknown type is reported as relaying them, matching the base class
        default."""
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None or adapter_cls.relays_files:
            return None
        return adapter_cls.display_name

    def get_config_schema(self, bridge_type: str) -> dict[str, object]:
        config_cls = self._config_registry.get(bridge_type)
        if config_cls is None:
            raise ValueError(f"Unknown bridge type: {bridge_type}")
        return config_cls.model_json_schema()

    def validate_connection_config(
        self, bridge_type: str, connection_config: dict[str, object]
    ) -> None:
        """Raise unless `connection_config` is valid for this bridge type.

        Editing a connection has to be checked before it is stored: a config
        the adapter cannot parse would take the bridge down on its next start,
        long after the request that caused it."""
        config_cls = self._config_registry.get(bridge_type)
        if config_cls is None:
            raise ValueError(f"Unknown bridge type: {bridge_type}")
        config_cls.model_validate(connection_config)

    def agent_bots_owner(
        self, bridge_type: str, connection_config: Mapping[str, object]
    ) -> str | None:
        """`PlatformAdapter.agent_bots_owner` for the type's adapter; None for
        a type with none registered."""
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            return None
        return adapter_cls.agent_bots_owner(connection_config)

    def edit_needs_credentials(
        self,
        bridge_type: str,
        current: Mapping[str, object],
        changes: Mapping[str, object],
    ) -> str | None:
        """`PlatformAdapter.edit_needs_credentials` for the type's adapter;
        None for a type with none registered."""
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            return None
        return adapter_cls.edit_needs_credentials(current, changes)

    async def check_edited_connection_config(
        self,
        *,
        bridge_id: str,
        bridge_type: str,
        current: Mapping[str, object],
        connection_config: dict[str, object],
    ) -> None:
        """Hold an edited config to what registration holds a new one to.

        An edit can change what registration checked — which workspace the
        bridge claims, or the credentials proving it — so it is checked the
        same way before it is stored: valid for the type, no claim another
        bridge holds, a URL Switch may reach, and credentials the platform
        accepts, unless the adapter says the edit from `current` needs no
        platform check (`PlatformAdapter.edit_needs_platform_check`). The URL
        is checked first because checking the credentials sends them to it.
        Raises `ValidationError`, `BridgeClaimConflict`, `BridgeStartRefused`
        or `BridgeCredentialError`.
        """
        self.validate_connection_config(bridge_type, connection_config)
        await self.reject_claim_conflict(
            bridge_type, connection_config, exclude_bridge_id=bridge_id
        )
        try:
            await self.check_outbound_urls(bridge_type, connection_config)
        except OutboundURLRefused as exc:
            raise BridgeStartRefused(f"Bridge {bridge_id}: {exc}") from exc
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is not None and adapter_cls.edit_needs_platform_check(
            current, connection_config
        ):
            await adapter_cls.verify_credentials(
                connection_config, outbound_policy=self._config.outbound_policy
            )

    async def start_all(self) -> None:
        # Every tenant's active bridges, read one tenant at a time. Which
        # tenants there are comes from the exemption (`db/tenant_lookup.py`);
        # each tenant's bridges are then an ordinary scoped read.
        #
        # This was one unscoped read, and under the runtime role it returned
        # nothing — which is indistinguishable from a deployment with no
        # bridges configured. No bridge started, and the line below said
        # "Starting 0 collaboration bridges" with no error anywhere to say
        # otherwise. It stayed invisible until a bridge row existed, because
        # Postgres does not evaluate a policy for a scan that finds no rows.
        #
        # Nothing is bound around `start`: the bridge's tenant is read from its
        # own row inside `start`, and bound by each unit of work that needs it.
        # Binding here would only decide what the long-lived task snapshots,
        # which is exactly what must not matter — `start` is also reached from
        # an HTTP request, and a bridge cannot run under whichever tenant
        # happened to restart it.
        bridges: list[CollaborationBridge] = []
        for tenant_id in await all_tenant_ids(self._session_factory):
            async with tenant_session(self._session_factory, tenant_id) as session:
                bridges.extend(await self._serving(session, tenant_id))

        logger.info("Wanting %d collaboration bridges", len(bridges))
        for bridge in bridges:
            self._want(bridge)

    async def start_quiet_copies(self) -> None:
        """Start, quietly, every wanted bridge this process does not hold.

        After the ownership's first balance (`main`), which has started the
        bridges this process holds: starting the others before it would build
        every bridge twice at boot, quiet and then listening.
        """
        for bridge_id in sorted(self._owned.wanted()):
            if self.holds(bridge_id) or bridge_id in self._bridges:
                continue
            try:
                await self.start(bridge_id)
            except BridgeStartRefused as exc:
                _log_refusal(bridge_id, exc, holder=False)
            except Exception:
                logger.exception("Failed to start bridge %s", bridge_id)

    def reserve_resource(self, resource: str, holder: str) -> None:
        """Keep a resource the deployment itself uses away from every bridge.

        The distributed Telegram app's bot is the case: its updates go to the
        webhook, and a self-registered bridge polling the same bot would fail
        against it — or, if it got there first, take every tenant's updates.
        """
        self._reserved_resources[resource] = holder

    async def reject_claim_conflict(
        self,
        bridge_type: str,
        connection_config: dict[str, object],
        *,
        exclude_bridge_id: str | None = None,
    ) -> None:
        """Refuse a bridge that would claim what another bridge already holds.

        Two kinds of claim: a host resource the process can hold once (see
        `PlatformAdapter.exclusive_resource`), and a platform workspace
        connected at most once on the instance (see
        `PlatformAdapter.claimed_workspace`). Checked against every stored
        bridge rather than the running set, so the answer does not depend on
        whether the incumbent happens to be up.

        Raises `BridgeClaimConflict`.
        """
        adapter_cls = self._adapter_registry.get(bridge_type)
        if adapter_cls is None:
            return
        await self.reject_held_claims(
            bridge_type,
            wanted_resource=adapter_cls.exclusive_resource(connection_config),
            wanted_workspace=adapter_cls.claimed_workspace(connection_config),
            exclude_bridge_id=exclude_bridge_id,
        )

    async def reject_held_claims(
        self,
        bridge_type: str,
        *,
        wanted_resource: str | None,
        wanted_workspace: str | None,
        exclude_bridge_id: str | None,
    ) -> None:
        """`reject_claim_conflict` for claims the caller already knows, as
        the adapter would declare them: for asking before there is a whole
        connection config, as a Signal daemon is checked before an account
        on it is picked. The same refusals, in the same words.

        Raises `BridgeClaimConflict`.
        """
        if wanted_resource is None and wanted_workspace is None:
            return
        holder = (
            None
            if wanted_resource is None
            else self._reserved_resources.get(wanted_resource)
        )
        if holder is not None:
            raise BridgeClaimConflict(
                f"{wanted_resource} is this deployment's own {holder} and cannot "
                "also be connected as a bridge. Use a bot of your own."
            )

        # Captured before the loop below rebinds per tenant. This method is
        # only ever reached from an authenticated request or an install the
        # state token binds, so what is bound going in *is* the caller's
        # tenant — the loop then replaces it, once per tenant, for the scoped
        # read of that tenant's bridges. A call with nothing bound is treated
        # as belonging to no tenant at all rather than guessed at: it can never
        # match `other.tenant_id`, so it falls straight into the cross-tenant
        # branch below and gets the non-disclosing message. Fail closed, not
        # open.
        caller_tenant_id = current_tenant_id()

        # Deliberately across every tenant. Two tenants binding the same Slack
        # workspace, or the same Teams listen port, is precisely the collision
        # this exists to refuse — the claim is a property of the host and the
        # platform, not of a tenant — so narrowing to the caller's tenant would
        # make it miss the case it was written for.
        existing: list[CollaborationBridge] = []
        for tenant_id in await all_tenant_ids(self._session_factory):
            async with tenant_session(self._session_factory, tenant_id) as session:
                existing.extend(await self._bridge_store.get_all(session))
        for other in existing:
            # Guard the None case explicitly: an unflushed row has no id yet, and
            # `other.id == exclude_bridge_id` would then be None == None and skip
            # a bridge that genuinely holds the claim.
            if exclude_bridge_id is not None and other.id == exclude_bridge_id:
                continue
            if other.type != bridge_type:
                continue
            other_cls = self._adapter_registry.get(other.type)
            if other_cls is None:
                continue
            other_config = other.connection_config or {}
            try:
                held_resource = other_cls.exclusive_resource(other_config)
                held_workspace = other_cls.claimed_workspace(other_config)
            except Exception:
                # A stored config we can no longer parse should not block a new
                # bridge — it is its own problem, and it is already logged when
                # that bridge tries to start.
                logger.warning(
                    "Could not read the claims of bridge %s (%s)",
                    other.id,
                    other.type,
                    exc_info=True,
                )
                continue
            if wanted_resource is not None and held_resource == wanted_resource:
                wanted = wanted_resource
                same_tenant_advice = (
                    f"two {bridge_type} bridges cannot share it. Delete that "
                    "bridge first, or give this one a different listen_port in "
                    "its connection_config — noting the Helm chart publishes "
                    "only one Teams port, so a second one needs its own Service "
                    "port and route."
                )
            elif wanted_workspace is not None and held_workspace == wanted_workspace:
                wanted = wanted_workspace
                same_tenant_advice = (
                    "a workspace can be connected only once. Delete that bridge "
                    "first if this one is meant to replace it."
                )
            else:
                continue
            if caller_tenant_id is not None and other.tenant_id == caller_tenant_id:
                # The incumbent is the caller's own bridge, so naming it tells
                # the caller nothing they cannot already see on their own
                # bridge list — and the name is what turns this from "refused"
                # into "refused, and here is the one to delete or move".
                raise BridgeClaimConflict(
                    f"'{other.display_name}' already uses {wanted} on this "
                    f"instance, and {same_tenant_advice}"
                )
            # The incumbent belongs to a different tenant (or the caller's
            # tenant could not be determined at all — see the fail-closed note
            # above). Refuse the same way, but without the incumbent's display
            # name or tenant: naming either would tell tenant A that tenant B
            # exists, is on this instance, and holds this specific workspace or
            # port, none of which A has any business learning from an error
            # message. `wanted` itself is not a new disclosure — it is an echo
            # of the connection_config the caller just submitted, not
            # information about the incumbent.
            #
            # "already claimed on this instance" is still a narrow leak: it
            # tells the caller *someone* holds this claim, which they would
            # not otherwise know. That is unavoidable if the collision is to be
            # refused at all rather than silently misconfigured, and it is a
            # great deal less than a bridge name and a tenant identity.
            logger.warning(
                "Refused to register a %s bridge for tenant %s: %s is already "
                "held by bridge %s in tenant %s",
                bridge_type,
                caller_tenant_id,
                wanted,
                other.id,
                other.tenant_id,
            )
            raise BridgeClaimConflict(
                f"{wanted} is already claimed by a {bridge_type} bridge on "
                "this instance and cannot be shared. This is an instance-wide "
                "limit, not specific to your workspace; an operator can see "
                "which bridge holds it."
            )

    async def register(
        self,
        *,
        bridge_type: str,
        display_name: str,
        connection_config: dict[str, object],
        channel_creation_enabled: bool,
        preconfigured: bool,
    ) -> CollaborationBridge:
        adapter_cls = self._adapter_registry.get(bridge_type)
        config_cls = self._config_registry.get(bridge_type)
        if adapter_cls is None or config_cls is None:
            raise ValueError(f"Unknown bridge type: {bridge_type}")

        if channel_creation_enabled and not adapter_cls.supports_channel_creation:
            raise ValueError(
                f"{bridge_type} cannot create channels from Switch, so this "
                "messaging app cannot be allowed to. Create the chat on the "
                "platform and add the bot to it; Switch adopts it as a room."
            )

        # Fill in what the adapter generates, validate the result, and persist
        # the validated form — not the raw request — so a value minted here is
        # stored once and never re-derived.
        connection_config = await adapter_cls.prepare_config(connection_config)
        # Asked of the platform before registration is serialised: a platform
        # may be a server the tenant chose, and a slow one would otherwise
        # hold up every registration in this process.
        provisioned = await adapter_cls.provision(
            connection_config, outbound_policy=self._config.outbound_policy
        )
        try:
            checked = await self._checked_config(
                adapter_cls=adapter_cls,
                config_cls=config_cls,
                bridge_type=bridge_type,
                connection_config=provisioned.config,
            )
            async with self._register_lock:
                return await self._register_checked(
                    bridge_type=bridge_type,
                    display_name=display_name,
                    connection_config=checked,
                    channel_creation_enabled=channel_creation_enabled,
                    preconfigured=preconfigured,
                )
        except BaseException:
            if provisioned.undo is not None:
                try:
                    await provisioned.undo()
                except Exception:
                    logger.exception(
                        "A %s connection failed after Switch made what it asked "
                        "for on the platform, and Switch could not take that "
                        "back; it is left there",
                        bridge_type,
                    )
            raise

    async def _checked_config(
        self,
        *,
        adapter_cls: type[PlatformAdapter],
        config_cls: type[BridgeConnectionConfig],
        bridge_type: str,
        connection_config: dict[str, object],
    ) -> dict[str, object]:
        """The settings validated, claiming nothing another bridge holds,
        their addresses allowed by the outbound policy, and their credentials
        accepted by the platform. The claim is asked again once registration
        is serialised (`_register_checked`); asked here too, credentials for a
        bridge that would be refused are never sent."""
        validated = config_cls.model_validate(connection_config)
        checked = validated.model_dump(mode="json")
        await self.reject_claim_conflict(bridge_type, checked)
        await self.check_outbound_urls(bridge_type, checked)

        # Before anything is written. The adapter runs in a background task
        # whose failures are logged and swallowed, so credentials that are wrong
        # would otherwise be stored, reported as success, and only surface later
        # as an unrelated-looking error. Failing here also avoids leaving an
        # orphan client identity behind for a bridge that was never viable.
        await adapter_cls.verify_credentials(
            checked, outbound_policy=self._config.outbound_policy
        )
        return checked

    async def _register_checked(
        self,
        *,
        bridge_type: str,
        display_name: str,
        connection_config: dict[str, object],
        channel_creation_enabled: bool,
        preconfigured: bool,
    ) -> CollaborationBridge:
        await self.reject_claim_conflict(bridge_type, connection_config)

        workspace_consumer_record = await self._client_lifecycle.create_client(
            client_type="bridge",
            display_name=f"bridge-{bridge_type}-{display_name}",
            localpart=_workspace_consumer_localpart(bridge_type, display_name),
        )
        raw_tenant_id = getattr(workspace_consumer_record, "tenant_id", None)
        tenant_id = (
            raw_tenant_id
            if isinstance(raw_tenant_id, str) and raw_tenant_id
            else require_tenant_id()
        )

        bridge = CollaborationBridge(
            tenant_id=tenant_id,
            type=bridge_type,
            display_name=display_name,
            connection_config=connection_config,  # type: ignore[arg-type]
            client_id=workspace_consumer_record.id,
            status="active",
            channel_creation_enabled=channel_creation_enabled,
            preconfigured=preconfigured,
        )
        async with tenant_session(self._session_factory, tenant_id) as session:
            await self._bridge_store.create(session, bridge)
            await session.commit()

        # Configured, which is not the same as connected — `bridge_connected`
        # says the platform answered. A deployment with many of these and few
        # of those is one whose setup is failing, and only the pair shows it.
        emit_safely(
            self._telemetry,
            "connector_configured",
            {
                "bridge_platform": normalise_platform(bridge_type),
                "is_preconfigured": preconfigured,
            },
        )

        try:
            # Which process holds it is settled first, so it starts once, in
            # the form it will run here.
            self._newer(bridge.id, self._stamp())
            self._want(bridge)
            await self._owned.settle()
            failed = self._failed_take_overs.pop(bridge.id, None)
            if failed is not None:
                raise failed
            if not self.holds(bridge.id):
                await self.start(bridge.id)
        except Exception:
            # Stored and not startable is a half state: a row that fails every
            # boot, and for an install a second bridge on the next attempt. So
            # a bridge whose start is refused outright is not kept. Once its
            # adapter is connecting, in the background, a failure is the
            # bridge's own — logged and reported like any other start's — and
            # credentials were already checked before anything was stored.
            logger.exception(
                "Collaboration bridge %s (%s) could not start; removing it",
                bridge.id,
                bridge_type,
            )
            try:
                await self.remove(bridge.id)
            except Exception:
                # The start failure is what the caller needs to see; this one
                # is logged rather than raised in its place.
                logger.exception(
                    "Collaboration bridge %s could not be removed after failing "
                    "to start; its record remains",
                    bridge.id,
                )
            raise

        logger.info(
            "Registered collaboration bridge %s (%s): %s",
            bridge.id,
            bridge_type,
            display_name,
        )
        self._announce(bridge.id)
        return bridge

    def _stamp(self) -> int:
        self._stamps += 1
        return self._stamps

    def _newer(self, bridge_id: str, stamp: int) -> bool:
        """Whether a read or change stamped `stamp` is newer than what settled
        the bridge here, recording it as what settles it now if so."""
        if stamp < self._stamped.get(bridge_id, 0):
            return False
        self._stamped[bridge_id] = stamp
        return True

    def _bridge_lock(self, bridge_id: str) -> asyncio.Lock:
        lock = self._bridge_locks.get(bridge_id)
        if lock is None:
            lock = self._bridge_locks[bridge_id] = asyncio.Lock()
        return lock

    def _running(self, bridge_id: str) -> CollaborationCore | None:
        bridge = self._bridges.get(bridge_id)
        task = self._tasks.get(bridge_id)
        if bridge is None or task is None or task.done():
            return None
        return bridge

    async def start(self, bridge_id: str) -> None:
        """Start a bridge here, listening if this process holds it and quietly
        otherwise. One already running in that form is left as it is, and one
        running in the other form is restarted in this one."""
        async with self._bridge_lock(bridge_id):
            await self._start_locked(bridge_id)

    async def _start_locked(self, bridge_id: str) -> None:
        running = self._running(bridge_id)
        if running is not None and running.active == self.holds(bridge_id):
            return
        if running is not None or bridge_id in self._bridges:
            await self._stop_locked(bridge_id, reason="restart")
        await self._start_bridge(bridge_id)

    async def _start_bridge(self, bridge_id: str) -> None:
        """Build and run a bridge here, listening if this process holds it and
        quietly otherwise, reporting a failure even before one is ever run.

        Everything here runs before `_run_bridge` is scheduled, so nothing
        downstream reports a raise from this method. Unreported it would be an
        attempt counted in neither the numerator nor the denominator of the
        connect success rate — and the attempts that fail here are the ones
        that failed hardest. The `try` below reports and re-raises unchanged,
        so the caller (an HTTP handler, `start_all`, `restart`) is unaffected.

        Once `_run_bridge` is scheduled this method returns without waiting on
        it, so there is no window where both this method and that task's own
        handler could report the same attempt.
        """
        # `bridge_platform` is required on every `bridge_connected` event, but
        # a bridge whose row cannot even be read has no platform to name.
        # `unknown`, not `none`: every bridge here is on some platform, so
        # `none` would be a claim — and the one this catalogue reserves for a
        # room with no bridge at all.
        platform = "unknown"
        adapter_cls: type[PlatformAdapter] | None = None
        fence = self._owned.fence(bridge_id)
        active = fence is not None
        read_back_from = self._read_back_from.pop(bridge_id, None)
        # Before the first statement that can fail, so a bridge that never gets
        # past reading its own row still reports how long that took.
        self._connect_started[bridge_id] = time.monotonic()
        try:
            # Two steps, because this is the point where the bridge's tenant
            # is not yet known: the exemption answers which tenant the id is
            # in (`db/tenant_lookup.py`), and the row itself is then read
            # scoped to it. Reached both from boot, with nothing bound, and
            # from an HTTP request, where what is bound is the caller's
            # tenant and not necessarily the bridge's — so this deliberately
            # does not inherit.
            tenant_id = await tenant_of_collaboration_bridge(
                self._session_factory, bridge_id
            )
            if tenant_id is None:
                raise ValueError(f"Bridge not found: {bridge_id}")
            self._bridge_tenants[bridge_id] = tenant_id
            async with tenant_session(self._session_factory, tenant_id) as session:
                bridge = await self._bridge_store.get(session, bridge_id)
                archived = await is_archived(session, tenant_id)
            if bridge is None:
                raise ValueError(f"Bridge not found: {bridge_id}")
            # Before the row is recorded as started from, and not as a
            # refusal remembered: once the workspace is restored, the same row
            # starts it.
            if archived:
                raise BridgeWorkspaceArchived(
                    f"Bridge {bridge_id} is in an archived workspace, so it does "
                    "not run until the workspace is restored"
                )
            # Recorded before anything can fail: a re-check started from the
            # same row does not try again what failed here, as one process
            # tried a failing bridge once until it was edited or restarted.
            started_from = _started_from(bridge)
            self._started_rows[bridge_id] = started_from
            platform = normalise_platform(bridge.type)
            if self._refused_rows.get(bridge_id) == started_from:
                raise _RefusedBefore(
                    f"Bridge {bridge_id} was refused here before and has not "
                    "changed since; edit or restart it to try again"
                )

            adapter_cls = self._adapter_registry.get(bridge.type)
            config_cls = self._config_registry.get(bridge.type)
            unoffered = self._unoffered.get(bridge.type)
            if unoffered is not None:
                name, flags = unoffered
                raise BridgeStartRefused(
                    f"Bridge {bridge_id} is on {name}, which this server does "
                    f"not offer. Turn on the {' or '.join(sorted(flags))} "
                    "feature flag to run it"
                )
            if adapter_cls is None or config_cls is None:
                raise ValueError(f"Unknown bridge type: {bridge.type}")

            # Registration refuses a conflicting bridge, but rows predating
            # that check still exist, and start_all would otherwise walk into
            # the bind error one of them causes. Say which bridge holds it
            # instead.
            wanted = adapter_cls.exclusive_resource(bridge.connection_config or {})
            if wanted is not None and wanted in self._reserved_resources:
                raise ValueError(
                    f"Cannot start bridge {bridge_id} ({bridge.type}): {wanted} "
                    f"is this deployment's own "
                    f"{self._reserved_resources[wanted]}. Give the bridge a bot "
                    "of its own."
                )
            if wanted is not None:
                for other_id, held in self._held_resources.items():
                    if held == wanted and other_id != bridge_id:
                        raise ValueError(
                            f"Cannot start bridge {bridge_id} ({bridge.type}): "
                            f"{wanted} is already held by bridge {other_id}. "
                            "Only one of them can run; delete one, or give it "
                            "a different listen_port."
                        )
            workspace = adapter_cls.claimed_workspace(bridge.connection_config or {})
            if workspace is not None:
                for other_id, held in self._running_workspaces.items():
                    if held != workspace or other_id == bridge_id:
                        continue
                    low, high = sorted((bridge_id, other_id))
                    pair = (workspace, low, high)
                    if pair in self._shared_workspaces_said:
                        continue
                    self._shared_workspaces_said.add(pair)
                    if adapter_cls.shared_claim_is_a_fault:
                        logger.warning(
                            "Bridge %s (%s) connects %s, which bridge %s also "
                            "connects. Both get every event and relay it; "
                            "one of them needs a bot of its own.",
                            bridge_id,
                            bridge.type,
                            workspace,
                            other_id,
                        )
                    else:
                        logger.info(
                            "Bridge %s (%s) connects %s, which bridge %s also "
                            "connects. Its events may reach either bridge's "
                            "tenant; delete one of them unless that is "
                            "intended.",
                            bridge_id,
                            bridge.type,
                            workspace,
                            other_id,
                        )

            typed_config = config_cls.model_validate(bridge.connection_config or {})
            await self.check_start_guards(
                bridge_id=bridge_id,
                tenant_id=tenant_id,
                bridge_type=bridge.type,
                connection_config=bridge.connection_config or {},
            )
            adapter = adapter_cls(config=typed_config)  # type: ignore[call-arg]
            adapter.set_listening(active)
            adapter.set_hold_check(lambda: self._owned.surely_holds(bridge_id))
            adapter.set_tenant_id(tenant_id)
            adapter.set_bridge_id(bridge_id)
            adapter.set_tenant_bridges_reader(
                lambda: self._tenant_bridge_ids(tenant_id)
            )
            adapter.set_session_factory(self._session_factory)
            adapter.set_outbound_policy(self._config.outbound_policy)
            adapter.set_feature_flags(self._config.feature_flags)
            adapter.set_service_url_persister(
                lambda service_url: self._persist_service_url(
                    bridge_id, tenant_id, service_url
                )
            )
            adapter.set_channel_team_persister(
                lambda channel_id, team_id: self._persist_channel_team(
                    bridge_id, tenant_id, channel_id, team_id
                )
            )
            adapter.set_default_team_writer(
                lambda expected, team_id: self._write_default_team(
                    bridge_id, tenant_id, expected, team_id
                )
            )
            adapter.set_holder_relay(
                lambda request: self._relay_to_holder(bridge_id, request)
            )
            if adapter_cls.persists_adapter_state:
                adapter.set_adapter_state(bridge.adapter_state)
                adapter.set_adapter_state_persister(
                    lambda state: self._persist_adapter_state(
                        bridge_id, tenant_id, fence, adapter, state
                    )
                )
            adapter.set_max_attachment_bytes(self._config.agent_media_max_bytes)
            adapter.set_third_party_avatars(self._config.third_party_avatars_enabled)
            adapter.set_gateway_public_url(self._config.gateway_public_url)
            adapter.set_dashboard_base_url(self._config.dashboard_base_url)

            callback_endpoint = self._callback_ingress.endpoint_for(
                bridge.type, bridge_id
            )
            adapter.set_callback_endpoint(callback_endpoint)
            self._callback_endpoints[bridge_id] = callback_endpoint
            if adapter_cls.receives_webhooks:
                adapter.set_webhook_url(self.webhook_url(bridge_id, bridge.type))

            gateway_warning = gateway_url_warning(
                self._config.gateway_public_url, adapter_cls.renders_custom_url_schemes
            )
            if gateway_warning:
                logger.warning(
                    "%s (bridge %s, %s)", gateway_warning, bridge_id, bridge.type
                )

            async with tenant_session(self._session_factory, tenant_id) as session:
                workspace_consumer_record = await self._client_store.get(
                    session, bridge.client_id
                )
            if workspace_consumer_record is None:
                raise ValueError(f"Bridge client not found: {bridge.client_id}")

            collaboration_core = CollaborationCore(
                bridge_id=bridge_id,
                bridge_tenant_id=tenant_id,
                bridge_type=bridge.type,
                bridge_display_name=bridge.display_name,
                adapter=adapter,
                room_store=self._room_store,
                external_user_store=self._external_user_store,
                bridge_message_map_store=self._bridge_message_map_store,
                channel_connection_notice_store=ChannelConnectionNoticeStore(),
                agent_store=self._agent_store,
                client_store=self._client_store,
                room_service=self._room_service,
                client_lifecycle=self._client_lifecycle,
                provisioning=self._provisioning,
                session_factory=self._session_factory,
                id_server_name=self._config.id_server_name,
                workspace_consumer_transport_user_id=workspace_consumer_record.transport_user_id,
                max_attachment_bytes=self._config.agent_media_max_bytes,
                session_activity_listener=self._session_activity_listener,
                session_activity_service=self._session_activity_service,
                connections=self._connections,
                active=active,
                telemetry=self._telemetry,
                trust_client=self._trust_client,
            )

            collaboration_core.set_inbound_limits(
                InboundLimits.from_config(self._config)
            )
            if active and read_back_from is not None:
                collaboration_core.read_back_from(read_back_from)

            # Only where this process holds the bridge: everywhere else the
            # bridge relays nothing out, and its rooms are read by the holder.
            workspace_consumer: WorkspaceConsumer | None = None
            if fence is not None:
                workspace_consumer = WorkspaceConsumer(
                    collaboration_core=collaboration_core,
                    actor=Actor(
                        client_id=workspace_consumer_record.id,
                        tenant_id=workspace_consumer_record.tenant_id,
                        transport_user_id=workspace_consumer_record.transport_user_id,
                        display_name=workspace_consumer_record.display_name,
                        session_factory=self._session_factory,
                        client_store=self._client_store,
                        config=WorkspaceConsumerConfig(bridge_id=bridge_id),
                        transport_factory=self._client_factory.transport_for,
                    ),
                )
                self._workspace_consumers[bridge_id] = workspace_consumer
                self._workspace_cursors[bridge_id] = ConsumerCursors(
                    writer=self._cursor_writer,
                    store=self._cursor_store,
                    tenant_id=workspace_consumer_record.tenant_id,
                    client_id=workspace_consumer_record.id,
                    fence=fence,
                    actor_role=workspace_consumer.actor.role,
                    on_lost=self._owned.lost,
                )

            for listener in self._bridge_starting_listeners:
                listener(adapter)

            # Stashed rather than passed: `_run_bridge`'s signature is what
            # the tenant-binding tests patch.
            self._bridge_facts[bridge_id] = (bridge.type, bridge.created_at)
            self._bridge_names[bridge_id] = bridge.display_name
            if bridge.preconfigured:
                self._preconfigured.add(bridge_id)
            else:
                self._preconfigured.discard(bridge_id)
            task = asyncio.create_task(
                self._run_bridge(
                    bridge_id, tenant_id, collaboration_core, workspace_consumer
                )
            )
            self._bridges[bridge_id] = collaboration_core
            self._tasks[bridge_id] = task
            self._started.add(bridge_id)
            self._platforms_seen.add(normalise_platform(bridge.type))
            self._running_adapter_classes[bridge_id] = adapter_cls
            if wanted is not None:
                self._held_resources[bridge_id] = wanted
            if workspace is not None:
                self._running_workspaces[bridge_id] = workspace

            logger.info(
                "Started collaboration bridge %s (%s), %s",
                bridge_id,
                bridge.type,
                "listening" if active else "quiet: another process holds it",
            )
        except Exception as exc:
            self._workspace_consumers.pop(bridge_id, None)
            self._workspace_cursors.pop(bridge_id, None)
            if isinstance(exc, _RefusedBefore):
                # Not an attempt: reported, and counted, when it was refused.
                self._connect_started.pop(bridge_id, None)
                raise
            if isinstance(exc, BridgeWorkspaceArchived):
                # Not an attempt either: closed on purpose, not failing.
                self._connect_started.pop(bridge_id, None)
                raise
            if isinstance(exc, BridgeStartRefused):
                refused_from = self._started_rows.get(bridge_id)
                if refused_from is not None:
                    self._refused_rows[bridge_id] = refused_from
            if not active:
                # Reported by the process that holds the bridge, once.
                self._connect_started.pop(bridge_id, None)
                raise
            self._note_connect_failure(bridge_id)
            # Resolved before the call, never inside its argument list: an
            # expression there is evaluated before `emit_safely` is entered, so
            # anything it raised would escape the guard — replacing the
            # bridge's own exception with a meaningless one, and taking the
            # event this method exists to emit with it.
            reason = _failure_reason(exc, adapter_cls)
            duration_ms = self._connect_duration_ms(bridge_id)
            emit_safely(
                self._telemetry,
                "bridge_connected",
                {
                    "bridge": "collaboration",
                    "bridge_platform": platform,
                    "outcome": "failure",
                    "failure_reason": reason,
                    "duration_ms": duration_ms,
                },
            )
            raise

    async def _persist_service_url(
        self, bridge_id: str, tenant_id: str, service_url: str
    ) -> None:
        """Persist an outbound serviceUrl an adapter learned from inbound traffic
        so outbound survives a restart (used by the Teams adapter).

        Called from inside the adapter's own task, which binds nothing, so the
        bridge's tenant is carried here explicitly rather than inherited."""
        await self._config.outbound_policy.check_url(service_url)
        async with tenant_session(self._session_factory, tenant_id) as session:
            await self._bridge_store.set_service_url(session, bridge_id, service_url)
            await session.commit()

    async def _persist_adapter_state(
        self,
        bridge_id: str,
        tenant_id: str,
        fence: Fence | None,
        adapter: PlatformAdapter,
        state: dict[str, object],
    ) -> None:
        """Save what a bridge's adapter keeps between runs (`adapter_state`),
        only from `adapter` while it is the bridge's running one, and only
        while the bridge's lease is still this process's under `fence`, the
        hold that adapter was started with. A quiet copy, an adapter stopped
        or rebuilt since, or a holder taken over would overwrite what the
        bridge's running holder saved. Raises `AdapterStateNotSaved` when
        refused.

        The lease is read from its row, not from what this process holds: a
        bridge being stopped for a hand-over or a shutdown is no longer held
        here (`OwnedKind._stop_held`), yet its lease is this process's until
        the stop is done and it is let go of, and what the adapter does as it
        stops is what the next holder must read. The row is locked for share
        until the commit, so a claim taking the bridge over waits for this
        save, and a holder already taken over is refused.

        Called from inside the adapter's own task, which binds nothing, so the
        bridge's tenant is carried here explicitly rather than inherited."""
        if fence is None:
            raise AdapterStateNotSaved(
                f"Bridge {bridge_id} runs quietly in this process, so its "
                "adapter's state is saved by the process that holds it"
            )
        running = self._bridges.get(bridge_id)
        if running is None or running.adapter is not adapter:
            raise AdapterStateNotSaved(
                f"This adapter of bridge {bridge_id} was stopped or rebuilt, so "
                "its state was not saved"
            )
        async with tenant_session(self._session_factory, tenant_id) as session:
            held = await session.scalar(
                select(OwnershipLease.token)
                .where(
                    OwnershipLease.kind == fence.kind,
                    OwnershipLease.key == fence.key,
                    OwnershipLease.process_id == fence.process_id,
                    OwnershipLease.token == fence.token,
                )
                .with_for_update(read=True)
            )
            if held is None:
                raise AdapterStateNotSaved(
                    f"Bridge {bridge_id}'s lease was let go of or taken over "
                    "since this adapter started, so its state was not saved"
                )
            await self._bridge_store.set_adapter_state(session, bridge_id, state)
            await session.commit()

    async def _persist_channel_team(
        self, bridge_id: str, tenant_id: str, channel_id: str, team_id: str
    ) -> None:
        """Persist the team an adapter learned a channel belongs to, so channel
        capture survives a restart (used by the Teams adapter)."""
        async with tenant_session(self._session_factory, tenant_id) as session:
            await self._bridge_store.set_channel_team(
                session, bridge_id, channel_id, team_id
            )
            await session.commit()

    async def _write_default_team(
        self,
        bridge_id: str,
        tenant_id: str,
        expected: str | None,
        team_id: str | None,
    ) -> bool:
        """Change a bridge's default team as it joins or leaves teams, unless
        it was changed meanwhile; whether it was (used by the Teams adapter).

        Unlike what a bridge learns from traffic, this is an edit: every other
        process rebuilds its copy from the new row, so a channel created
        through any of them goes where the default team now says. The copy
        that made the change already runs with it, so the row it now runs from
        is recorded as the one it started from, and the re-check leaves it
        running, including one that reads the row while it is being written."""
        written: str | None = None
        try:
            async with tenant_session(self._session_factory, tenant_id) as session:
                bridge = await self._bridge_store.replace_team(
                    session, bridge_id, expected=expected, team_id=team_id
                )
                if bridge is not None:
                    written = _started_from(bridge)
                    self._rows_being_written[bridge_id] = written
                await session.commit()
                # Only a copy still started here runs with the change; one
                # stopped meanwhile is started from the row when it next is.
                if written is not None and bridge_id in self._started_rows:
                    self._started_rows[bridge_id] = written
        finally:
            self._rows_being_written.pop(bridge_id, None)
        if written is None:
            logger.info(
                "Collaboration bridge %s's default team was not changed from %s "
                "to %s: it had been changed meanwhile",
                bridge_id,
                expected,
                team_id,
            )
            return False
        logger.info(
            "Collaboration bridge %s's default team is now %s (was %s)",
            bridge_id,
            team_id,
            expected,
        )
        self._announce(bridge_id)
        return True

    async def _record_bridge_memberships(
        self, bridge_id: str, tenant_id: str, client_id: str
    ) -> None:
        """Make the bridge's rooms its recorded memberships before it starts.

        A bridge belongs in every room it carries, and that was expressed by
        inviting its client and letting the message bus hold the membership,
        so nothing wrote it down. Once `client_rooms` became what a client
        reads its rooms from, a bridge that had never been re-invited was in
        none of them: it still received from the platform, because inbound
        posts into a room by id, and relayed nothing back out.

        Run at every start rather than repaired once, because the rooms a
        bridge carries change while it is stopped.
        """
        async with tenant_session(self._session_factory, tenant_id) as session:
            missing = await self._room_store.bridge_rooms_without_client(
                session, bridge_id, client_id
            )
            for room_id in missing:
                await self._room_store.add_client(session, client_id, room_id)
            await session.commit()
        added = len(missing)
        if added:
            logger.info(
                "Recorded bridge %s as a member of %d room(s) it carries",
                bridge_id,
                added,
            )

    async def _run_bridge(
        self,
        bridge_id: str,
        tenant_id: str,
        collaboration_core: CollaborationCore,
        workspace_consumer: WorkspaceConsumer | None,
    ) -> None:
        """The bridge's own long-lived task: until stopped, the workspace
        consumer where this process holds the bridge, and nothing but the
        quiet adapter elsewhere.

        `no_tenant` first, because an `asyncio.Task` snapshots the contextvars
        of whoever created it — and `start` is reached from an HTTP request as
        often as from boot, so without this the bridge would spend its whole
        life acting as the operator who happened to restart it. Nothing here
        is ambient afterwards: `_record_bridge_memberships` binds the bridge's
        tenant for its own writes, `CollaborationCore.start` binds it around each
        piece of bridge-level loading it does, and `workspace_consumer.start()` —
        which runs until shutdown — binds nothing at all, leaving each
        delivery to bind the tenant of the room it is for.
        """
        platform, configured_at = self._bridge_facts.get(bridge_id, ("none", None))
        with no_tenant():
            connected = False
            try:
                if workspace_consumer is not None:
                    await self._record_bridge_memberships(
                        bridge_id, tenant_id, workspace_consumer.client_id
                    )
                await collaboration_core.start()
                # The one point that means "connected": `start()` only
                # launched this task, and what follows runs until the bridge
                # is stopped.
                connected = True
                self._connected.add(bridge_id)
                self._crash_retry_count.pop(bridge_id, None)
                if workspace_consumer is None:
                    # Quiet: serving requests and webhooks until stopped.
                    await asyncio.Event().wait()
                    return
                await self._report_connector_up(bridge_id, platform, configured_at)
                cursors = self._workspace_cursors.get(bridge_id)
                if (
                    cursors is None
                    or self._workspace_consumers.get(bridge_id)
                    is not workspace_consumer
                ):
                    # Stopped, or stopped and started again, while it was
                    # coming up: this consumer is not to read at all.
                    return
                await workspace_consumer.start(cursors)
            except Exception as exc:
                logger.exception("Bridge %s crashed", bridge_id)
                self._bridges.pop(bridge_id, None)
                self._tasks.pop(bridge_id, None)
                self._held_resources.pop(bridge_id, None)
                self._running_workspaces.pop(bridge_id, None)
                # Before anything is awaited: a start of the same bridge in
                # the meantime records its own, which this must not undo. A
                # failure before the adapter came up never connected at all.
                self._connected.discard(bridge_id)
                adapter_cls = self._running_adapter_classes.pop(bridge_id, None)
                # The adapter may already have asked to be served before the
                # failure, so a crash that leaves the endpoint registered
                # leaves presses being handled by a bridge that is not running.
                endpoint = self._callback_endpoints.pop(bridge_id, None)
                if endpoint is not None:
                    await endpoint.withdraw()
                # What the bridge started, its platform connection above all,
                # would otherwise run on beside the bridge tried in its place.
                try:
                    await collaboration_core.stop()
                except Exception:
                    logger.exception(
                        "Could not stop bridge %s after it crashed", bridge_id
                    )
                # Resolved here rather than inside the argument lists below,
                # for the reason `start` gives: an expression there runs
                # outside `emit_safely`'s guard, and this one is on the path of
                # a task nobody awaits, where anything it raised would surface
                # only as "Task exception was never retrieved" at collection.
                reason = _failure_reason(exc, adapter_cls)
                if _is_passing(exc, reason):
                    self._retry_after_crash(bridge_id)
                if workspace_consumer is None:
                    # Reported by the process that holds the bridge, once.
                    self._connect_started.pop(bridge_id, None)
                elif connected:
                    emit_safely(
                        self._telemetry,
                        "bridge_disconnected",
                        {
                            "bridge": "collaboration",
                            "bridge_platform": normalise_platform(platform),
                            "reason": reason,
                        },
                    )
                else:
                    self._note_connect_failure(bridge_id)
                    duration_ms = self._connect_duration_ms(bridge_id)
                    emit_safely(
                        self._telemetry,
                        "bridge_connected",
                        {
                            "bridge": "collaboration",
                            "bridge_platform": normalise_platform(platform),
                            "outcome": "failure",
                            "failure_reason": reason,
                            "duration_ms": duration_ms,
                        },
                    )

    def _retry_after_crash(self, bridge_id: str) -> None:
        """Try a bridge that crashed on a passing failure again, after a wait.

        Otherwise it stays down until someone restarts it or the process is
        replaced: on pilot a minute of exhausted database pool kept a Slack
        bridge down for 52.
        """
        if bridge_id in self._crash_retries or self._owned.stopping:
            return
        tries = self._crash_retry_count.get(bridge_id, 0)
        delay = CRASH_RETRY_DELAYS[min(tries, len(CRASH_RETRY_DELAYS) - 1)]
        self._crash_retry_count[bridge_id] = tries + 1
        logger.warning(
            "Trying bridge %s again in %.0f s; it crashed on a passing failure",
            bridge_id,
            delay,
        )
        self._crash_retries[bridge_id] = asyncio.create_task(
            self._crash_retry(bridge_id, delay)
        )

    async def _crash_retry(self, bridge_id: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            self._crash_retries.pop(bridge_id, None)
            raise
        # Gone before the try, so a crash during it can schedule the next.
        self._crash_retries.pop(bridge_id, None)
        if (
            self._owned.stopping
            or bridge_id not in self._started
            or self._running(bridge_id) is not None
        ):
            return
        # Forgotten so the re-check starts it again from the same row.
        self._started_rows.pop(bridge_id, None)
        try:
            await self.reconcile_bridge(bridge_id)
        except Exception as exc:
            if _is_passing(exc, _failure_reason(exc, None)):
                self._retry_after_crash(bridge_id)
            else:
                logger.exception("Trying bridge %s again failed", bridge_id)

    def _note_connect_failure(self, bridge_id: str) -> None:
        """Remember that this bridge failed to come up.

        In memory, so a restart forgets and `failed_attempts_before_success`
        under-reports a connector whose struggles spanned one. Still the only
        signal separating "hard to set up" from "nobody tried it until March".
        """
        self._connect_failures[bridge_id] = self._connect_failures.get(bridge_id, 0) + 1

    def _connect_duration_ms(self, bridge_id: str) -> float | None:
        """How long this bridge's connect attempt took, in whole milliseconds.

        Spent on read: an attempt has exactly one outcome, and the next one
        starts its own clock in `start()`. Monotonic rather than the wall
        clock, so an NTP step mid-connect cannot produce a negative number or
        an hour that never passed.

        None, which leaves the property off the event, when no reading was
        taken. That should not happen — every path to an outcome goes through
        `start()` — but reporting `0` would assert the connect was
        instantaneous, which is the one thing it certainly was not.
        """
        started = self._connect_started.pop(bridge_id, None)
        if started is None:
            return None
        return round((time.monotonic() - started) * 1000)

    async def _report_connector_up(
        self, bridge_id: str, platform: str, configured_at: object
    ) -> None:
        """Report a bridge reaching the platform, and the effort it took.

        `bridge_connected` fires every time, so a flapping bridge shows up.
        `connector_added` fires only on the first ever connect.
        `first_connector_added` is the first connector a *person* added: a
        preconfigured one never claims it, or a bundled connector would take
        it seconds after install on every deployment that ships one.
        """
        preconfigured = bridge_id in self._preconfigured
        kind, person = await self._who_connected(bridge_id, preconfigured)
        emit_safely_as(
            self._telemetry,
            "bridge_connected",
            # Whoever connected it, but every reconnect as well: not them doing
            # something now.
            Attribution(
                source=current_attribution().source, person=person, on_behalf=True
            ),
            {
                "bridge": "collaboration",
                "bridge_platform": normalise_platform(platform),
                "outcome": "success",
                "failure_reason": "none",
                "duration_ms": self._connect_duration_ms(bridge_id),
            },
        )

        # The first successful connect for this bridge, ever. Claimed against
        # the bridge id so restarting a working bridge does not re-report a
        # setup that happened months ago — and claimed whether or not telemetry
        # is on, unlike the milestones. `connector_added` measures setup time,
        # configuration saved to first connect; a first connect nobody was told
        # about is setup that went unmeasured, and reporting it the day
        # telemetry is switched on would report the connector's whole age.
        first_connect = await claim_milestone(
            self._session_factory, f"{CONNECTOR_ADDED_PREFIX}{bridge_id}"
        )
        if self._telemetry is None:
            return
        if first_connect:
            self._report_connector_added(
                bridge_id,
                platform,
                configured_at,
                preconfigured=preconfigured,
                connection_kind=kind,
                person=person,
            )
            if not preconfigured:
                reach(
                    self._telemetry,
                    self._session_factory,
                    person=person,
                    milestone="messaging_app_connected",
                    route="none",
                    source=current_attribution().source,
                )
        # Claimed while telemetry is off too, so switching it on later does
        # not report a connector added long before. Once-ever, so a bridge
        # that already reported still asks, in case the deployment-wide claim
        # was lost.
        if not preconfigured:
            await self._telemetry.emit_milestone(
                "first_connector_added", bridge_platform=normalise_platform(platform)
            )

    def _report_connector_added(
        self,
        bridge_id: str,
        platform: str,
        configured_at: object,
        *,
        preconfigured: bool,
        connection_kind: str,
        person: str | None,
    ) -> None:
        assert self._telemetry is not None
        emit_safely_as(
            self._telemetry,
            "connector_added",
            Attribution(source=current_attribution().source, person=person),
            {
                "bridge_platform": normalise_platform(platform),
                "seconds_since_install": seconds_since_install(
                    self._telemetry.installed_at
                ),
                "seconds_since_configured": seconds_since(configured_at),
                "is_preconfigured": preconfigured,
                "is_first_connector": (
                    not preconfigured and not self._any_connector_before(bridge_id)
                ),
                "failed_attempts_before_success": self._connect_failures.pop(
                    bridge_id, 0
                ),
                "connection_kind": connection_kind,
            },
        )

    async def _who_connected(
        self, bridge_id: str, preconfigured: bool
    ) -> tuple[str, str | None]:
        """How a bridge was connected, and the person who connected it: the
        installer of the official app, or whoever registered the workspace's
        own app (its audit event), or nobody for one the setup step added.
        Kept per bridge, since neither changes; read only while reporting.
        A lookup that fails reports `unknown` and nobody."""
        if preconfigured:
            return "preconfigured", None
        known = self._connected_by.get(bridge_id)
        if known is not None:
            return known
        if self._telemetry is None or not self._telemetry.enabled:
            return "unknown", None
        try:
            tenant_id = await tenant_of_collaboration_bridge(
                self._session_factory, bridge_id
            )
            if tenant_id is None:
                return "unknown", None
            async with tenant_session(self._session_factory, tenant_id) as session:
                installer = (
                    await session.execute(
                        select(MessagingInstall.installed_by_user_id)
                        .where(MessagingInstall.bridge_id == bridge_id)
                        .order_by(MessagingInstall.installed_at.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                registrar = (
                    None
                    if installer is not None
                    else (
                        await session.execute(
                            select(AuditEvent.actor_user_id)
                            .where(
                                AuditEvent.action == AuditAction.BRIDGE_CREATED,
                                AuditEvent.target_id == bridge_id,
                            )
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                )
        except Exception:
            logger.warning(
                "Could not read who connected bridge %s; its events say unknown.",
                bridge_id,
                exc_info=True,
            )
            return "unknown", None
        found: tuple[str, str | None] = (
            ("official_app", installer)
            if installer is not None
            else ("own_app", registrar)
        )
        self._connected_by[bridge_id] = found
        return found

    def note_preconfigured(self, bridge_id: str, preconfigured: bool) -> None:
        """Follow a change to the row without a restart. Only a bridge this
        process has started is tracked; any other reads the row when it
        starts."""
        if bridge_id not in self._bridge_facts:
            return
        if preconfigured:
            self._preconfigured.add(bridge_id)
        else:
            self._preconfigured.discard(bridge_id)

    def _any_connector_before(self, bridge_id: str) -> bool:
        """Whether another bridge a person added was already running when this
        one came up. A preconfigured one does not count: it is there before
        anybody does anything."""
        return any(
            other != bridge_id and other not in self._preconfigured
            for other in self._bridges
        )

    async def stop(self, bridge_id: str, *, reason: str = "shutdown") -> None:
        async with self._bridge_lock(bridge_id):
            await self._stop_locked(bridge_id, reason=reason)

    async def _stop_locked(self, bridge_id: str, *, reason: str) -> None:
        # A try after a crash is moot once the bridge is stopped, except when
        # it is that try doing the stopping.
        retry = self._crash_retries.get(bridge_id)
        if retry is not None and retry is not asyncio.current_task():
            self._crash_retries.pop(bridge_id, None)
            retry.cancel()
        # The workspace consumer first, and gracefully: it finishes the
        # message in hand and stores how far it got, so whoever holds the
        # bridge next neither posts it again nor skips it.
        workspace_consumer = self._workspace_consumers.pop(bridge_id, None)
        cursors = self._workspace_cursors.pop(bridge_id, None)
        if workspace_consumer is not None:
            await workspace_consumer.stop()
            running = self._tasks.get(bridge_id)
            if running is not None:
                await asyncio.wait({running}, timeout=STOP_GRACE_SECONDS)
        if cursors is not None:
            try:
                await cursors.flush()
            except Exception:
                logger.warning(
                    "Could not store bridge %s's progress as it stopped; whoever "
                    "holds it next handles its last messages again, and posts "
                    "none of them twice",
                    bridge_id,
                    exc_info=True,
                )
        # Before the adapter goes, so a press in flight is answered as gone
        # rather than handled by a bridge that is halfway shut down.
        endpoint = self._callback_endpoints.pop(bridge_id, None)
        if endpoint is not None:
            await endpoint.withdraw()
        collaboration_core = self._bridges.get(bridge_id)
        was_connected = bridge_id in self._connected
        self._connected.discard(bridge_id)
        try:
            if collaboration_core:
                await collaboration_core.stop()
        finally:
            # Unregistered whatever the stop raised, as the lease is let go
            # of all the same: left here, the copy would read as running and
            # be stopped again at shutdown.
            task = self._tasks.pop(bridge_id, None)
            if task and not task.done():
                task.cancel()

            self._bridges.pop(bridge_id, None)
            self._held_resources.pop(bridge_id, None)
            self._running_workspaces.pop(bridge_id, None)
            self._running_adapter_classes.pop(bridge_id, None)
            self._started.discard(bridge_id)
            # A bridge cancelled before it connected never reaches an outcome, and
            # `_run_bridge`'s handler does not catch `CancelledError`, so its
            # reading would otherwise sit here for the life of the process — and be
            # spent by the *next* attempt on the same id, which would then report a
            # duration measured from the one before it.
            self._connect_started.pop(bridge_id, None)
            self._started_rows.pop(bridge_id, None)
        logger.info("Stopped collaboration bridge %s", bridge_id)

        # `_bridges` membership is set before the connection is attempted, so
        # on its own it would report a bridge that never connected. Reported
        # where the bridge was held, once.
        if (
            collaboration_core is not None
            and was_connected
            and collaboration_core.active
        ):
            platform, _ = self._bridge_facts.get(bridge_id, ("none", None))
            emit_safely(
                self._telemetry,
                "bridge_disconnected",
                {
                    "bridge": "collaboration",
                    "bridge_platform": normalise_platform(platform),
                    "reason": reason,
                },
            )

    async def restart(self, bridge_id: str) -> None:
        """Stop and start a bridge so it picks up its stored config, here and
        in every other process.

        An adapter is built from the config it was given at start, so an edit
        is inert until the bridge is rebuilt."""
        # Asked for explicitly, so a bridge refused before is tried again.
        self._refused_rows.pop(bridge_id, None)
        self._newer(bridge_id, self._stamp())
        await self.stop(bridge_id, reason="restart")
        try:
            await self.start(bridge_id)
        except BridgeWorkspaceArchived:
            # An edit stored in an archived workspace, by an organization
            # admin who may still enter it: it takes effect on restore.
            logger.info(
                "Collaboration bridge %s stays stopped: its workspace is archived",
                bridge_id,
            )
            return
        logger.info("Restarted collaboration bridge %s", bridge_id)
        self._announce_restart(bridge_id)

    async def restarted_elsewhere(self, bridge_id: str) -> None:
        """Another process restarted the bridge: restart this process's copy
        too, or try it again from a row this process saw refused or crash.

        A restart reaches whichever process took the request, and that may be
        a quiet copy: what an adapter settles once as it starts, such as
        whether it may manage roles on its platform, is settled in the process
        holding the bridge. So a copy running here is rebuilt as well.

        A restart does not change the row, so `reconcile_bridge` alone would
        leave every copy here as it is."""
        if self._owned.stopping:
            return
        self._refused_rows.pop(bridge_id, None)
        if self._running(bridge_id) is not None:
            logger.info(
                "Collaboration bridge %s was restarted elsewhere; restarting it",
                bridge_id,
            )
            await self.stop(bridge_id, reason="restart")
        self._started_rows.pop(bridge_id, None)
        await self.reconcile_bridge(bridge_id)

    async def stop_all(self) -> None:
        """Stop every bridge still running here, as the process shuts down.
        The ones it held were stopped and handed over first
        (`Ownership.stop`); these are its quiet copies. A quiet copy still
        starting is given the grace period to finish, so it is stopped whole
        rather than cancelled halfway through being built."""
        starting = list(self._quiet_starts.values())
        if starting:
            _, unfinished = await asyncio.wait(starting, timeout=STOP_GRACE_SECONDS)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)
        logger.info("Stopping all %d collaboration bridges", len(self._bridges))
        for bridge_id in list(self._bridges):
            await self.stop(bridge_id)
        await self._callback_ingress.stop()

    # ── Ownership ────────────────────────────────────────────────────────────

    async def _take_over(self, bridge_id: str, fence: Fence) -> None:
        """This process now holds the bridge: rebuild its quiet copy here as
        the listening one. Called by the ownership with the hold in place."""
        logger.info("Taking over collaboration bridge %s", bridge_id)
        self._failed_take_overs.pop(bridge_id, None)
        if fence.unheld_since is not None:
            self._read_back_from[bridge_id] = fence.unheld_since
        try:
            await self.start(bridge_id)
        except BridgeStartRefused as exc:
            # Said here, once and without a stack trace, rather than raised
            # for the ownership to log as an exception at every hand-over:
            # the reason is the whole story. The hold is kept either way.
            self._failed_take_overs[bridge_id] = exc
            _log_refusal(bridge_id, exc, holder=True)
        except Exception as exc:
            self._failed_take_overs[bridge_id] = exc
            raise
        finally:
            # Read back by the start just made, or by none: never by a later
            # one, after what it would read from is long past.
            self._read_back_from.pop(bridge_id, None)

    async def _hand_over(self, bridge_id: str) -> None:
        """This process no longer holds the bridge: stop listening, finish the
        message in hand, and run on as a quiet copy if the bridge is still
        wanted here. The quiet copy starts in the background, so the next
        holder is not kept waiting on this process's platform calls."""
        logger.info("Handing collaboration bridge %s over", bridge_id)
        await self.stop(bridge_id, reason="restart")
        if self._owned.wants(bridge_id) and not self._owned.stopping:
            self._start_quietly(bridge_id)

    def _start_quietly(self, bridge_id: str) -> None:
        async def run() -> None:
            try:
                with no_tenant():
                    async with self._bridge_lock(bridge_id):
                        # Removed, or the process began shutting down, since
                        # the hand-over: nothing is to run here any more.
                        if not self._owned.wants(bridge_id) or self._owned.stopping:
                            return
                        await self._start_locked(bridge_id)
            except asyncio.CancelledError:
                raise
            except BridgeStartRefused as exc:
                _log_refusal(bridge_id, exc, holder=False)
            except Exception:
                logger.exception(
                    "Collaboration bridge %s could not start quietly here after "
                    "being handed over",
                    bridge_id,
                )
            finally:
                if self._quiet_starts.get(bridge_id) is asyncio.current_task():
                    del self._quiet_starts[bridge_id]

        self._quiet_starts[bridge_id] = asyncio.create_task(run())

    def _want(self, bridge: CollaborationBridge) -> None:
        """This process could hold `bridge`, beside whatever its platform
        says it must be held with (`PlatformAdapter.held_with`)."""
        adapter_cls = self._adapter_registry.get(bridge.type)
        held_with = (
            adapter_cls.held_with(bridge.connection_config or {})
            if adapter_cls is not None
            else None
        )
        self._owned.want(bridge.id, placed_with=held_with)

    def holds(self, bridge_id: str) -> bool:
        """Whether this process holds the bridge and listens for it."""
        return self._owned.fence(bridge_id) is not None

    def _relay_to_holder(self, bridge_id: str, request: dict[str, str]) -> None:
        if self._signals is None:
            logger.warning(
                "Collaboration bridge %s has work for its holder and no signal "
                "bus to send it on; dropping %r",
                bridge_id,
                request,
            )
            return
        self._signals.for_holder(bridge_id, request)

    async def receive_relayed(self, bridge_id: str, request: dict[str, str]) -> None:
        """Work a quiet copy of the bridge in another process relayed to its
        holder. Done here only if this process holds the bridge and its copy
        is running; otherwise it is another process's, or nobody's until the
        next holder catches up as it takes the bridge over."""
        if not self.holds(bridge_id):
            return
        running = self._running(bridge_id)
        if running is None or not running.active:
            return
        with no_tenant():
            await running.adapter.receive_relayed(request)

    # ── Changes made in other processes ──────────────────────────────────────

    async def reconcile_bridge(self, bridge_id: str) -> None:
        """Bring this process's copy of one bridge in line with its row, after
        another process registered, edited or removed it."""
        stamp = self._stamp()
        tenant_id = await tenant_of_collaboration_bridge(
            self._session_factory, bridge_id
        )
        bridge: CollaborationBridge | None = None
        if tenant_id is not None:
            async with tenant_session(self._session_factory, tenant_id) as session:
                # An archived workspace's bridge reads as one removed: stopped
                # and let go of here, and started again from its row once the
                # workspace is restored.
                if not await is_archived(session, tenant_id):
                    bridge = await self._bridge_store.get(session, bridge_id)
        await self._reconcile_row(bridge_id, bridge, stamp)

    async def reconcile_and_announce(self, bridge_id: str) -> None:
        """`reconcile_bridge` here, then the same in every other process: for
        a change to the bridge's workspace, such as archiving it, rather than
        to its own row."""
        await self.reconcile_bridge(bridge_id)
        self._announce(bridge_id)

    async def reconcile_all(self) -> None:
        """`reconcile_bridge` for every bridge stored or running here, reading
        the rows one tenant at a time.

        A bridge settled here by a newer read or change than this one is left
        alone: the rows are older than that (a bridge registered while they
        were read would read as removed)."""
        stamp = self._stamp()
        rows: dict[str, CollaborationBridge] = {}
        for tenant_id in await all_tenant_ids(self._session_factory):
            async with tenant_session(self._session_factory, tenant_id) as session:
                rows.update(
                    (bridge.id, bridge)
                    for bridge in await self._serving(session, tenant_id)
                )
        # `_started` too: a bridge that crashed is out of `_bridges` but still
        # counted as expected (`crashed`, `running_count`), so once its row is
        # gone or inactive it has to be found here to be forgotten, or it reads
        # as crashed until the process restarts.
        bridge_ids = (
            set(rows) | set(self._bridges) | self._owned.wanted() | self._started
        )
        for bridge_id in sorted(bridge_ids):
            try:
                await self._reconcile_row(bridge_id, rows.get(bridge_id), stamp)
            except Exception:
                logger.warning(
                    "Could not bring collaboration bridge %s in line with its "
                    "row; retrying at the next re-check",
                    bridge_id,
                    exc_info=True,
                )

    async def _serving(
        self, session: AsyncSession, tenant_id: str
    ) -> list[CollaborationBridge]:
        """The tenant's active bridges, or none while it is archived."""
        if await is_archived(session, tenant_id):
            return []
        return await self._bridge_store.get_active(session)

    async def _reconcile_row(
        self, bridge_id: str, bridge: CollaborationBridge | None, stamp: int
    ) -> None:
        """Bring this process's copy of a bridge in line with its row.

        Stopped, and let go of, where the row is gone or no longer active.
        Wanted where it is new here, so the process that should hold it
        claims it. Started, or restarted, where this process has not started
        it from this version of the row. A bridge already started from this
        row is left alone, running or not: one that crashed or failed to
        start stays down until it is edited or restarted, as it does in a
        deployment of one process. A crash on a passing failure is the
        exception, tried again by `_retry_after_crash`.
        """
        if self._owned.stopping or not self._newer(bridge_id, stamp):
            return
        if bridge is None or bridge.status != "active":
            self._refused_rows.pop(bridge_id, None)
            if (
                self._owned.wants(bridge_id)
                or bridge_id in self._bridges
                or bridge_id in self._started
            ):
                logger.info(
                    "Collaboration bridge %s was removed elsewhere; stopping it",
                    bridge_id,
                )
                await self._owned.drop(bridge_id)
                await self.stop(bridge_id)
            if bridge is None:
                tenant_id = self._bridge_tenants.pop(bridge_id, None)
                if tenant_id is not None:
                    self._tell_tenant_bridge_removed(tenant_id)
            else:
                self._bridge_tenants[bridge_id] = bridge.tenant_id
            return
        if not self._owned.wants(bridge_id):
            # New here: which process holds it is settled first, so it starts
            # once, in the form it runs in.
            self._want(bridge)
            await self._owned.settle()
        if bridge_id in self._quiet_starts:
            # Starting in the background, from the row as it reads then.
            return
        started_from = self._started_rows.get(bridge_id)
        current = _started_from(bridge)
        if started_from == current:
            return
        if started_from is not None and self._rows_being_written.get(bridge_id) == (
            current
        ):
            return
        if started_from is None:
            logger.info(
                "Collaboration bridge %s was added elsewhere; starting it", bridge_id
            )
        else:
            logger.info(
                "Collaboration bridge %s was edited elsewhere; restarting it",
                bridge_id,
            )
            await self.stop(bridge_id, reason="restart")
        await self.start(bridge_id)

    def rooms_changed(self, bridge_id: str) -> None:
        """A room was bridged to `bridge_id` or unbridged from it, and the
        change has committed: every other process maps the bridge's rooms
        again, so none goes on carrying a channel into a room it no longer
        serves. Called by whoever made the change, after it has mapped its own
        copy."""
        if self._signals is not None:
            self._signals.rooms_changed(bridge_id)

    async def reload_rooms(self, bridge_id: str) -> None:
        """Map the rooms of one bridge running here as their rows say."""
        bridge = self._bridges.get(bridge_id)
        if bridge is not None:
            await bridge.reload_channel_map()

    async def reload_all_rooms(self) -> None:
        """`reload_rooms` for every bridge running here."""
        for bridge_id in sorted(self._bridges):
            try:
                await self.reload_rooms(bridge_id)
            except Exception:
                logger.warning(
                    "Could not map collaboration bridge %s's rooms again; "
                    "retrying at the next re-check",
                    bridge_id,
                    exc_info=True,
                )

    async def recheck_all_rooms(self) -> None:
        """The periodic re-check of every bridge running here: each maps its
        rooms again only when they read differently from its last mapping."""
        for bridge_id in sorted(self._bridges):
            bridge = self._bridges.get(bridge_id)
            if bridge is None:
                continue
            try:
                await bridge.recheck_channel_map()
            except Exception:
                logger.warning(
                    "Could not map collaboration bridge %s's rooms again; "
                    "retrying at the next re-check",
                    bridge_id,
                    exc_info=True,
                )

    def agents_changed(
        self, tenant_id: str, client_ids: frozenset[str] | None = None
    ) -> None:
        """Agents were registered, renamed or deleted in `tenant_id`, maybe by
        another process: every bridge of the tenant running here provisions
        the platform identities of the agents of `client_ids` again, or of
        every agent when None."""
        for bridge in self.bridges_for_tenant(tenant_id):
            bridge.agents_changed(client_ids)

    async def remove(self, bridge_id: str) -> None:
        """Disconnect a messaging app and take its identities with it.

        Everything Switch created to talk to this platform goes: the bridge's
        own client, and the human actor behind every person Switch saw
        on it. Leaving those behind is not a tidiness problem: the bridge
        client's name is derived from the app's type and display name,
        so an operator who disconnects an app and reconnects one named the same
        collided with the row left by the last one.

        One transaction, all or nothing. The clients are children of nothing
        but the bridge, and external-user rows point at them, so within it the
        dependents go before the clients or the foreign keys refuse. The
        clients are stopped before it opens; see `delete_record` for why.
        """
        tenant_id = await tenant_of_collaboration_bridge(
            self._session_factory, bridge_id
        )
        if tenant_id is None:
            raise ValueError(f"Bridge not found: {bridge_id}")
        bound = current_tenant_id()
        if bound is not None and bound != tenant_id:
            logger.warning(
                "Refused to remove bridge %s from tenant %s: it belongs to tenant %s",
                bridge_id,
                bound,
                tenant_id,
            )
            raise ValueError(f"Bridge not found: {bridge_id}")

        # The durable record, not `self._connected`: that is empty until a
        # connect succeeds *in this process*, so a connector that worked for
        # months and was down at removal would report "never connected".
        was_connected = await milestone_claimed(
            self._session_factory, f"{CONNECTOR_ADDED_PREFIX}{bridge_id}"
        )
        running = self._bridges.get(bridge_id)
        if running is not None:
            try:
                # The tenant's own others alone: what a bridge holds on its
                # platform is never another tenant's to keep.
                await running.adapter.withdraw(
                    [
                        other.adapter
                        for other in self.bridges_for_tenant(tenant_id)
                        if other is not running
                    ]
                )
            except Exception:
                logger.error(
                    "Collaboration bridge %s could not let go of everything it "
                    "held on its platform; removing it anyway",
                    bridge_id,
                    exc_info=True,
                )
        else:
            logger.warning(
                "Collaboration bridge %s is not running, so it cannot let go of "
                "what it holds on its platform itself; removing it anyway",
                bridge_id,
            )
        # Held here or not, let go of it: no process is to take it over. A
        # quiet copy waiting to start finds it no longer wanted.
        self._newer(bridge_id, self._stamp())
        await self._owned.drop(bridge_id)
        await self.stop(bridge_id)
        async with tenant_session(self._session_factory, tenant_id) as session:
            bridge = await self._bridge_store.get(session, bridge_id)
            human_actors = await self._external_user_store.get_by_bridge(
                session, bridge_id
            )

        removed = [u.client_id for u in human_actors if u.client_id]
        if bridge is not None:
            removed.append(bridge.client_id)
        for client_id in removed:
            await self._client_lifecycle.stop(client_id)

        async with tenant_session(self._session_factory, tenant_id) as session:
            dependent_rooms = await self._room_store.get_by_bridge(session, bridge_id)
            room_count = len(dependent_rooms)
            flagged_room_names: list[str] = []
            purge_after: datetime | None = None
            if dependent_rooms:
                disconnected_at = datetime.now(UTC)
                purge_after = disconnected_at + timedelta(
                    days=self.UNINSTALL_PURGE_GRACE_DAYS
                )
                logger.warning(
                    "Detaching %d room(s) from collaboration bridge %s before removal; "
                    "flagged for message purge after %s: %s",
                    len(dependent_rooms),
                    bridge_id,
                    purge_after.isoformat(),
                    ", ".join(room.id for room in dependent_rooms),
                )
                for room in dependent_rooms:
                    flagged_room_names.append(room.name)
                    await self._room_store.clear_bridge(
                        session,
                        room.id,
                        disconnected_at=disconnected_at,
                        purge_after=purge_after,
                    )
            await self._external_user_store.delete_by_bridge(session, bridge_id)
            await self._bridge_store.delete(session, bridge_id)
            for client_id in removed:
                await self._client_lifecycle.delete_record(session, client_id)
            admin_emails: list[str] = []
            if dependent_rooms and self._mailer is not None:
                admin_emails = list(
                    (
                        await session.scalars(
                            select(User.email)
                            .join(TenantMember, TenantMember.user_id == User.id)
                            .where(
                                TenantMember.tenant_id == tenant_id,
                                TenantMember.role == "admin",
                            )
                        )
                    ).all()
                )
            await session.commit()

        if flagged_room_names and purge_after is not None:
            if self._mailer is None:
                logger.warning(
                    "Cannot notify workspace admins about disconnected bridge %s "
                    "(%d room(s) scheduled for purge on %s): no mailer configured",
                    bridge_id,
                    len(flagged_room_names),
                    purge_after.date().isoformat(),
                )
            else:
                platform_name = bridge.type if bridge is not None else "messaging"
                subject = (
                    f"Switch: {platform_name.title()} app disconnected — "
                    f"{len(flagged_room_names)} room(s) scheduled for message cleanup"
                )
                body = (
                    f"The {platform_name} integration was disconnected or uninstalled.\n\n"
                    f"{len(flagged_room_names)} room(s) were flagged for automatic message "
                    f"and artifact deletion on {purge_after.date().isoformat()} "
                    f"({self.UNINSTALL_PURGE_GRACE_DAYS} days from now):\n"
                    + "\n".join(f"  - {name}" for name in flagged_room_names)
                    + "\n"
                )
                for admin_email in admin_emails:
                    try:
                        await self._mailer.send_plain_notice(
                            to=admin_email, subject=subject, body=body
                        )
                    except Exception:
                        logger.warning(
                            "Could not email workspace admin about disconnected bridge %s",
                            bridge_id,
                            exc_info=True,
                        )

        logger.info(
            "Removed collaboration bridge %s and %d client identities",
            bridge_id,
            len(removed),
        )
        self._announce(bridge_id)
        self._tell_tenant_bridge_removed(tenant_id)

        if bridge is not None:
            emit_safely(
                self._telemetry,
                "connector_removed",
                {
                    "bridge_platform": normalise_platform(bridge.type),
                    "age_days": age_days(bridge.created_at),
                    # A connector removed having never connected is a failed
                    # setup; one removed after months of service is a
                    # decision. Reporting both as "removed" would hide the
                    # first, which is the one worth acting on.
                    "was_ever_connected": was_connected,
                    "room_count": room_count,
                },
            )
        # Every per-bridge map keyed by an id that will never be seen again.
        # Bridge ids are fresh UUIDs, so a deployment that repeatedly connects
        # and removes connectors grows these without bound otherwise.
        self._bridge_facts.pop(bridge_id, None)
        self._bridge_tenants.pop(bridge_id, None)
        self._preconfigured.discard(bridge_id)
        self._connect_failures.pop(bridge_id, None)
        self._connect_started.pop(bridge_id, None)
        self._failed_take_overs.pop(bridge_id, None)
        self._refused_rows.pop(bridge_id, None)
        self._crash_retry_count.pop(bridge_id, None)
        self._shared_workspaces_said = {
            pair for pair in self._shared_workspaces_said if bridge_id not in pair[1:]
        }
        lock = self._bridge_locks.get(bridge_id)
        if lock is not None and not lock.locked():
            del self._bridge_locks[bridge_id]

    def get(self, bridge_id: str) -> CollaborationCore | None:
        """The running bridge for ``bridge_id``, if it is the bound tenant's.

        The registry holds every tenant's bridges, so a caller acting for one
        tenant must not be handed another's. With no tenant bound (boot and
        the per-tenant fan-outs) there is nothing to compare against.
        """
        collaboration_core = self._bridges.get(bridge_id)
        if collaboration_core is None:
            return None
        bound = current_tenant_id()
        if bound is not None and collaboration_core.tenant_id != bound:
            logger.warning(
                "Refused bridge %s to tenant %s: it belongs to tenant %s",
                bridge_id,
                bound,
                collaboration_core.tenant_id,
            )
            return None
        return collaboration_core

    def expected_count(self) -> int:
        """Bridges that were started and have not been stopped deliberately."""
        return len(self._started)

    def running_count(self) -> int:
        """Of those, how many still have a task that has not finished.

        A bridge's task runs until shutdown, so a finished one has stopped
        serving whether it raised or returned.
        """
        running = 0
        for bridge_id in self._started:
            task = self._tasks.get(bridge_id)
            if bridge_id in self._bridges and task is not None and not task.done():
                running += 1
        return running

    def running_by_platform(self) -> dict[str, int]:
        """`running_count`, split by the platform each bridge talks to.

        The total answers "how many bridges died" and never "which", and which
        is the first thing anyone asks — a Slack outage and a misconfigured
        Teams app look identical in a single number. Read off `_bridge_facts`,
        which is written at start from the row, so a bridge whose `CollaborationCore`
        has already been discarded by a crash is still attributable.

        Every platform this process has ever started a bridge for appears,
        zero included — which is why it is seeded from `_platforms_seen` rather
        than from `_started` alone. A gauge that stops being reported is
        indistinguishable on a dashboard from one nobody is looking at, and
        "Slack went from one to zero" is the whole signal; `_started` drops a
        bridge that was stopped deliberately, so reading only that would end
        the series at exactly the moment it has something to say.

        A process that has never started a bridge reports nothing at all, and
        that is the honest answer rather than a gap: there is no bridge here to
        be up or down, and five platforms sitting at zero would invite an alert
        on a platform nobody configured.
        """
        counts: dict[str, int] = dict.fromkeys(self._platforms_seen, 0)
        for bridge_id in self._started:
            platform, _ = self._bridge_facts.get(bridge_id, ("none", None))
            name = normalise_platform(platform)
            task = self._tasks.get(bridge_id)
            alive = bridge_id in self._bridges and task is not None and not task.done()
            counts[name] = counts.get(name, 0) + (1 if alive else 0)
        return counts

    def crashed(self) -> list[tuple[str, str]]:
        """(platform, display name) of each started bridge whose task has died.

        `running_by_platform` says how many are down on a platform; this says
        which, so the alert can name the bridge instead of sending someone to
        the logs.
        """
        down = []
        for bridge_id in sorted(self._started):
            task = self._tasks.get(bridge_id)
            if bridge_id in self._bridges and task is not None and not task.done():
                continue
            platform, _ = self._bridge_facts.get(bridge_id, ("none", None))
            down.append(
                (
                    normalise_platform(platform),
                    self._bridge_names.get(bridge_id, bridge_id),
                )
            )
        return down

    def started_names(self) -> list[tuple[str, str]]:
        """(platform, display name) of each bridge started here, running or not.

        Lets this process report 0 for a bridge it runs, so a crash seen by a
        process that has since gone does not leave its alert firing.
        """
        return [
            (
                normalise_platform(
                    self._bridge_facts.get(bridge_id, ("none", None))[0]
                ),
                self._bridge_names.get(bridge_id, bridge_id),
            )
            for bridge_id in sorted(self._started)
        ]

    async def _tenant_bridge_ids(self, tenant_id: str) -> frozenset[str]:
        """Every bridge `tenant_id` has stored, running or not
        (`PlatformAdapter.set_tenant_bridges_reader`)."""
        async with tenant_session(self._session_factory, tenant_id) as session:
            return frozenset(
                bridge.id for bridge in await self._bridge_store.get_all(session)
            )

    def _tell_tenant_bridge_removed(self, tenant_id: str) -> None:
        """A bridge of `tenant_id` is gone: each of the tenant's bridges this
        process holds clears up after it (`PlatformAdapter.
        tenant_bridge_removed`)."""
        for sibling in self.bridges_for_tenant(tenant_id):
            if sibling.active:
                sibling.adapter.tenant_bridge_removed()

    def bridges_for_tenant(self, tenant_id: str) -> list[CollaborationCore]:
        """Running bridges belonging to `tenant_id`, and none other.

        `_bridges` is a flat, instance-wide dict, so this is the only way to
        act on a tenant's bridges — e.g. creating an agent's platform identity
        — without reaching another tenant's.
        """
        return [
            bridge for bridge in self._bridges.values() if bridge.tenant_id == tenant_id
        ]

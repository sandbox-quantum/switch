"""A gateway user in Switch rooms as themselves: membership, chats and sends.

Membership is the only read authority. A person sees a room when their
`member` client has a `client_rooms` row for it and they still hold a role in
the tenant; a room's visibility and any claimed platform account do not count.
Membership is granted by creating a chat, by a room manager (the room's owner
or the operator; administering the workspace is not enough) adding a tenant
member, or by a manager adding themselves.
It is also granted to a person in each chat they started that holds an agent
they own, for as long as it does:
`sync_owned_rooms` puts them in and takes back what was held only for that.
Other people's chats and rooms set up elsewhere never gain an agent's owner.

Requests a person may retry carry a request id, recorded in `chat_operations`
per user. The same id with the same payload answers what the first attempt
did; with a different payload it is refused.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
import weakref
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, cast

import markdown
from sqlalchemy import (
    BigInteger,
    ColumnElement,
    and_,
    delete,
    exists,
    false,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import messaging_platforms
from switch_core.addressing import allows_on_behalf_of, parse_policy
from switch_core.agent_display_name import defuse_label_markup
from switch_core.authz import (
    ORGANIZATION_ADMIN_ROLE,
    Principal,
    administers_tenant,
    validate_visibility_pair,
)
from switch_core.bridges.agent.protocol.agent_connections import AgentConnectionRegistry
from switch_core.bridges.agent.registration_bootstrap import is_bootstrap_owner
from switch_core.bridges.collaboration.models import (
    BridgeOperationError,
    ChannelInUse,
)
from switch_core.channel_links import channel_web_url
from switch_core.chats import MEMBER_CLIENT_TYPE, is_console_chat
from switch_core.chats.stream_reads import StreamReads
from switch_core.chats.views import (
    COMMAND_EVENT_TYPE,
    MESSAGE_EVENT_TYPE,
    SHOWN_EVENT_TYPES,
    ChatCardAnswer,
    ChatMention,
    card_answers,
)
from switch_core.clients.mentions import mention_regex, mentionable_text
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.id_lists import any_of
from switch_core.db.models import (
    Agent,
    AgentSessionActivityItem,
    ApprovalRequest,
    CardAnswer,
    ChatHidden,
    ChatOperation,
    ChatOwnerGrant,
    ChatRead,
    Client,
    ClientRoom,
    CollaborationBridge,
    MediaBlob,
    Message,
    MessageAttachment,
    Room,
    RoomGroup,
    TenantMember,
    UsageMetric,
    User,
    require_tenant_id,
    room_agents,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.media_store import MediaStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.room_role_store import RoomRoleStore
from switch_core.db.stores.room_store import (
    LINKED_CHANNEL_NAME_KEY,
    RoomStore,
    readable_by,
)
from switch_core.db.stores.session_activity_store import (
    RETRYABLE_TURN_STATUSES,
    AgentSessionActivityStore,
    ApprovalRequestStore,
)
from switch_core.db.stores.usage_store import UsageStore
from switch_core.db.stores.user_store import UserStore
from switch_core.delivery.addressing import MENTIONS_KEY, AddressingResolver
from switch_core.delivery.fan_out import ReachRefused
from switch_core.delivery.media_limits import (
    MediaPostTooLarge,
    MediaRateLimited,
    WorkspaceMediaFull,
)
from switch_core.delivery.send_limits import MessageTooLong, SendRateLimited
from switch_core.messages.notify import MessageListener
from switch_core.messages.row import attachments_in, message_row, new_event_id
from switch_core.observability.catalogue import MESSAGES_SENT
from switch_core.observability.metrics import metrics
from switch_core.provisioning import Provisioning
from switch_core.quotas import QuotaExceeded
from switch_core.room_read_only import read_only_state, refusal_text
from switch_core.room_service import RoomCreateConfig, RoomService
from switch_core.session_activity.listener import AgentSessionActivityListener
from switch_core.session_activity.maintenance import ACTIVITY_RETENTION
from switch_core.sessions.attachments import normalise_mime_type
from switch_core.telemetry import TelemetryService, emit_after_commit, emit_safely
from switch_core.telemetry.ages import age_days
from switch_core.telemetry.snapshot import normalise_channel_type
from switch_core.tenant_context import tenant_scope
from switch_core.transport.content import media_content, message_content
from switch_core.transport.observer import (
    ParticipantMessage,
    ParticipantMessageObserver,
    observe_safely,
)
from switch_core.transport.types import MessageFormat
from switch_core.trust.attachments import AttachmentsVerdict, check_attachments
from switch_core.trust.client import (
    TrustCheckResult,
    TrustClient,
    check_message,
    trust_annotation,
    trust_is_active,
)
from switch_core.ui_spec import (
    UI_CONTENT_KEY,
    UI_PRESS_KEY,
    ButtonProps,
    UISpecError,
    card_buttons,
    parse_ui_spec,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import CursorResult

    from switch_core.bridges.collaboration.lifecycle_service import (
        CollaborationBridgeLifecycleService,
    )
    from switch_core.chats.signals import ChatSignals
    from switch_core.delivery.router import MessageRouter, Routed

logger = logging.getLogger(__name__)

# Told the rooms whose part in a person's chats changed, or None for any.
MembershipWatcher = Callable[[list[str] | None], None]

# Fixed so the ids derived from it are stable across processes and releases.
_CHATS_NAMESPACE = uuid.UUID("6f1d3c2e-8a4b-4f5e-9c7d-2b1a0e9f8d7c")


class ChatError(Exception):
    """A refusal the gateway reports as `{"detail": {"code", "message"}}`."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class MemberRoom:
    """A room the caller is in, and whether it is one of their chats."""

    id: str
    listed: bool


def _is_chat() -> ColumnElement[bool]:
    """Whether a room is a chat: holding an agent, started in Switch Console,
    or on no messaging app."""
    return or_(
        exists().where(room_agents.c.room_id == Room.id),
        Room.metadata_.has_key("chat_operation_id"),
        Room.bridge_id.is_(None),
    )


@dataclass(frozen=True)
class StagedUpload:
    upload_id: str
    uri: str
    filename: str
    mimetype: str
    size: int


@dataclass(frozen=True)
class CardPress:
    """A press of a Button on an agent's card (`ui_spec`), which a send posts
    as the presser's message and records as the card's answer."""

    card: Message
    button: ButtonProps


RemovalReason = Literal["access", "unlisted"]

# Long enough for a welcome with tips; a greeting is not a document.
GREETING_MAX_CHARS = 4000
RoomControl = Literal["interrupt", "reset", "compact", "retry"]


def _hash(payload: dict[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _sent_kind(command: tuple[str, str] | None, content: dict[str, object]) -> str:
    """What a post was, as `MESSAGES_SENT` labels it. A command is an event,
    as the transport labels one a platform's bridge writes."""
    if command is not None:
        return "event"
    return "media" if "url" in content else "message"


#: The longest request id or upload id a Console client may name.
CLIENT_ID_MAX_CHARS = 128


def _require_client_id(field: str, value: str) -> None:
    if len(value) > CLIENT_ID_MAX_CHARS:
        raise ChatError(
            422,
            "ID_TOO_LONG",
            f"{field} is {len(value)} characters long; Switch accepts at most "
            f"{CLIENT_ID_MAX_CHARS}.",
        )


def _upload_key(upload_id: str) -> str:
    # Uploads share the per-user key space with requests; the prefix keeps a
    # client's upload id from ever colliding with one of its request ids.
    return f"upload:{upload_id}"


class ChatService:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        room_service: RoomService,
        provisioning: Provisioning,
        listener: MessageListener,
        activity_listener: AgentSessionActivityListener,
        room_store: RoomStore,
        agent_store: AgentStore,
        user_store: UserStore,
        message_store: MessageStore,
        router: MessageRouter,
        collab_lifecycle: CollaborationBridgeLifecycleService,
        media_store: MediaStore,
        usage_store: UsageStore,
        id_server_name: str,
        media_max_bytes: int,
        staged_upload_max_files: int,
        staged_upload_max_bytes: int,
        staged_upload_ttl: timedelta,
        connections: AgentConnectionRegistry,
        trust_client: TrustClient,
        message_observer: ParticipantMessageObserver,
        telemetry: TelemetryService | None,
        stream_slots: int | None = None,
        first_pass_slots: int | None = None,
    ) -> None:
        self.session_factory = session_factory
        # What this process's Console streams share: the slots their passes
        # hold a connection in (`stream_slots` and, for first passes,
        # `first_pass_slots`; None for no limit) and the pages of rooms' new
        # rows they read (`chats/stream_reads.py`).
        self.stream_reads = StreamReads(stream_slots, first_pass_slots)
        self._trust_client = trust_client
        # A post is stored straight through the router rather than sent by a
        # transport, so it is told to the observer here, as the transport
        # tells it of everything else said in a room.
        self._message_observer = message_observer
        self._telemetry = telemetry
        self._connections = connections
        self.listener = listener
        self.activity_listener = activity_listener
        self._activity_store = AgentSessionActivityStore()
        self._approval_store = ApprovalRequestStore()
        self._room_service = room_service
        self._provisioning = provisioning
        self._room_store = room_store
        self._agent_store = agent_store
        self._user_store = user_store
        self._message_store = message_store
        self._router = router
        self._collab_lifecycle = collab_lifecycle
        self._media_store = media_store
        self._usage_store = usage_store
        self._id_server_name = id_server_name
        self._media_max_bytes = media_max_bytes
        self._staged_upload_max_files = staged_upload_max_files
        self._staged_upload_max_bytes = staged_upload_max_bytes
        self._staged_upload_ttl = staged_upload_ttl
        self._locks: weakref.WeakValueDictionary[tuple[str, ...], asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._membership_watchers: dict[tuple[str, str], set[MembershipWatcher]] = {}
        self._agent_room_listeners: tuple[Callable[[str, list[str]], None], ...] = ()
        self._tasks: set[asyncio.Task[None]] = set()
        # Rooms whose people's streams are still to be woken, per tenant, and
        # the one task per tenant waking them (`rooms_changed`).
        self._changed_rooms: dict[str, dict[str, None]] = {}
        self._room_wakers: dict[str, asyncio.Task[None]] = {}
        # Where a change to people's chats made here is announced to the
        # other processes, once wired (`use_signals`).
        self._signals: ChatSignals | None = None
        self._addressing = AddressingResolver(
            room_store=room_store,
            room_role_store=RoomRoleStore(),
            client_store=ClientStore(),
            agent_store=agent_store,
            external_user_store=ExternalUserStore(),
            # Only role mentions consult liveness; a permission check never does.
            live_connection_ids=set,
        )

    @property
    def media_max_bytes(self) -> int:
        """The largest file a person may stage for a send."""
        return self._media_max_bytes

    @property
    def message_router(self) -> MessageRouter:
        return self._router

    # ── Membership signals ───────────────────────────────────────────────────

    def use_signals(self, signals: ChatSignals) -> None:
        """Where a change to people's chats made here is announced, so every
        other process wakes the streams it holds for them (`signals.py`)."""
        self._signals = signals

    def watch_memberships(
        self, tenant_id: str, user_id: str, callback: MembershipWatcher
    ) -> None:
        """Call `callback` whenever the user's chats change: at once when this
        process changed them, and once told when another process did. It is
        given the rooms that changed, or None when any may have."""
        self._membership_watchers.setdefault((tenant_id, user_id), set()).add(callback)

    def unwatch_memberships(
        self, tenant_id: str, user_id: str, callback: MembershipWatcher
    ) -> None:
        watchers = self._membership_watchers.get((tenant_id, user_id))
        if watchers is None:
            return
        watchers.discard(callback)
        if not watchers:
            del self._membership_watchers[(tenant_id, user_id)]

    def wake_membership_watchers(
        self, tenant_id: str, user_ids: list[str], room_ids: list[str] | None
    ) -> None:
        """Call every callback watching these users' chats in this process,
        with the rooms that changed (None: any)."""
        for user_id in user_ids:
            for callback in list(
                self._membership_watchers.get((tenant_id, user_id), ())
            ):
                callback(room_ids)

    def wake_all_membership_watchers(self) -> None:
        """Call every callback watching anyone's chats in this process, once,
        with any room in question."""
        for watchers in list(self._membership_watchers.values()):
            for callback in list(watchers):
                callback(None)

    def memberships_changed(
        self, tenant_id: str, user_ids: list[str], room_ids: list[str]
    ) -> None:
        """`_memberships_changed`, for a membership changed outside this
        service (an account taken out of every room, `room_moderation.py`)."""
        self._memberships_changed(tenant_id, user_ids, room_ids)

    def _memberships_changed(
        self, tenant_id: str, user_ids: list[str], room_ids: list[str]
    ) -> None:
        """The users' part in chats `room_ids` changed through this process
        (joined, left, or what their summaries show), and the change has
        committed: the streams here are woken at once, and the other
        processes are told to wake theirs. A stream re-reads which chats its
        person has on every wake, and re-summarises only these."""
        self.wake_membership_watchers(tenant_id, user_ids, room_ids)
        if self._signals is not None:
            self._signals.memberships_changed(tenant_id, user_ids, room_ids)

    def _lock(self, *key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    # ── Identity and access ──────────────────────────────────────────────────

    async def member_client(self, session: AsyncSession, user_id: str) -> Client | None:
        return (
            await session.execute(
                select(Client).where(
                    Client.tenant_id == require_tenant_id(),
                    Client.user_id == user_id,
                    Client.type == MEMBER_CLIENT_TYPE,
                )
            )
        ).scalar_one_or_none()

    async def member_actor(self, tenant_id: str, user: User) -> Client:
        """The user's member client in the tenant, created on first use."""
        async with self._lock("member", tenant_id, user.id):
            async with tenant_session(self.session_factory, tenant_id) as session:
                client = await self.member_client(session, user.id)
                if client is not None:
                    return client
                # Another process may be creating the same one: the first
                # insert wins, and this one reads what it wrote.
                created = await session.scalar(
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
                    .returning(Client.id)
                )
                await session.commit()
                if created is not None:
                    logger.info(
                        "Created member client %s for user %s", created, user.id
                    )
                client = await self.member_client(session, user.id)
                if client is None:
                    raise RuntimeError(
                        f"No member client for user {user.id} after creating one"
                    )
                return client

    async def has_tenant_role(
        self, session: AsyncSession, tenant_id: str, user_id: str
    ) -> bool:
        """Whether `user_id` stands in `tenant_id`: a membership row, or
        `org_admin` of its organization, read only when there is no row. Asked
        on every chat read and write."""
        if await self._user_store.tenant_role(session, tenant_id, user_id) is not None:
            return True
        return (
            await self._user_store.organization_role(session, tenant_id, user_id)
            == ORGANIZATION_ADMIN_ROLE
        )

    async def _room(self, session: AsyncSession, tenant_id: str, room_id: str) -> Room:
        room = await self._room_store.get(session, room_id)
        if room is None or room.tenant_id != tenant_id:
            raise ChatError(404, "ROOM_NOT_FOUND", "Room not found.")
        return room

    async def _visible_room(
        self, session: AsyncSession, tenant_id: str, user: User, room_id: str
    ) -> Room:
        """The room, when `user` may see it: the operator sees every room, and
        anyone else who stands in the tenant sees one open to the workspace or
        one they take part in (`readable_by`). Any other room is not found,
        exactly as an unknown id is, so a refusal never confirms that a
        private room exists. A caller who may see the room but not do what
        they asked is refused after this, naming why."""
        room = await self._room(session, tenant_id, room_id)
        if user.role == "admin":
            return room
        # Administering the workspace adds nothing to what a person may read.
        reader = Principal(user.id, is_admin=False, is_operator=False)
        if await self.has_tenant_role(
            session, tenant_id, user.id
        ) and await self._room_store.visible_room_ids(
            session, [room.id], readable_by(reader)
        ):
            return room
        raise ChatError(404, "ROOM_NOT_FOUND", "Room not found.")

    async def _is_in_room(
        self, session: AsyncSession, client_id: str, room_id: str
    ) -> bool:
        return bool(
            await session.scalar(
                select(
                    exists().where(
                        ClientRoom.client_id == client_id, ClientRoom.room_id == room_id
                    )
                )
            )
        )

    async def require_member(
        self, session: AsyncSession, tenant_id: str, user: User, room_id: str
    ) -> tuple[Room, Client]:
        """The room and the caller's member client, or a refusal.

        Checked on every read and write, and again when a retried request
        resumes, so removal from the room or the tenant takes effect at once.
        """
        room = await self._visible_room(session, tenant_id, user, room_id)
        refusal = ChatError(403, "NOT_A_MEMBER", "You are not a member of this chat.")
        if not await self.has_tenant_role(session, tenant_id, user.id):
            raise refusal
        client = await self.member_client(session, user.id)
        if client is not None and await self._is_in_room(session, client.id, room.id):
            return room, client
        if room.archived_at is None and await self.joins_as_owner(
            session, user.id, room.id
        ):
            await self.sync_owned_rooms(tenant_id, user.id)
            client = await self.member_client(session, user.id)
            if client is not None and await self._is_in_room(
                session, client.id, room.id
            ):
                return room, client
        raise refusal

    @staticmethod
    def can_manage(user: User, room: Room) -> bool:
        """Whether `user` may manage the chat: its owner, or the operator.
        Administering the workspace is not enough: a chat is its people's."""
        return user.role == "admin" or (
            room.owner_id is not None and room.owner_id == user.id
        )

    async def administers(
        self, session: AsyncSession, tenant_id: str, user: User
    ) -> bool:
        """Whether the user administers the tenant, which filing a chat in a
        room group takes. It reaches nobody's chat (`can_manage`)."""
        return administers_tenant(
            is_operator=user.role == "admin",
            tenant_role=await self._user_store.tenant_role(session, tenant_id, user.id),
            organization_role=await self._user_store.organization_role(
                session, tenant_id, user.id
            ),
        )

    async def head_seqs(
        self, session: AsyncSession, room_ids: list[str]
    ) -> dict[str, int]:
        return await self._message_store.head_seqs(session, room_ids)

    def _require_manager(self, user: User, room: Room) -> None:
        if not self.can_manage(user, room):
            raise ChatError(
                403,
                "NOT_A_MANAGER",
                "Only the room's owner can do that.",
            )

    async def _require_participant(
        self, session: AsyncSession, user: User, room: Room
    ) -> None:
        """Adding agents and people to a chat: anyone in it may, besides its
        manager. Taking them out stays the manager's (`_require_manager`)."""
        if self.can_manage(user, room):
            return
        client = await self.member_client(session, user.id)
        if client is None or not await self._is_in_room(session, client.id, room.id):
            raise ChatError(
                403,
                "NOT_IN_ROOM",
                "Only someone in the room can add agents or people to it.",
            )

    # ── Agent owners ─────────────────────────────────────────────────────────

    async def joins_as_owner(
        self, session: AsyncSession, user_id: str, room_id: str
    ) -> bool:
        """True when `sync_owned_rooms` keeps the user in this room."""
        return bool(
            await session.scalar(
                select(exists().where(Room.id == room_id, _owner_joins(user_id)))
            )
        )

    async def sync_owned_rooms(self, tenant_id: str, user_id: str) -> None:
        """Put the user in every live chat they started that holds an agent
        they own, and take back each membership held only for that once it no
        longer satisfies that rule.

        Such a membership is marked by a `ChatOwnerGrant`; being invited,
        creating the chat or joining as a manager removes the mark, and the
        membership then stays when the agent goes. Cheap when nothing changed:
        two queries.
        """
        kept = _owner_joins(user_id)
        async with self._lock("owned", tenant_id, user_id):
            async with tenant_session(self.session_factory, tenant_id) as session:
                if not await self.has_tenant_role(session, tenant_id, user_id):
                    return
                client = await self.member_client(session, user_id)
                joined: ColumnElement[bool] = (
                    exists().where(
                        ClientRoom.client_id == client.id,
                        ClientRoom.room_id == Room.id,
                    )
                    if client is not None
                    else false()
                )
                to_join = list(
                    (
                        await session.execute(
                            select(Room)
                            .where(
                                Room.tenant_id == tenant_id,
                                Room.archived_at.is_(None),
                                kept,
                                ~joined,
                            )
                            .order_by(Room.created_at)
                        )
                    )
                    .scalars()
                    .all()
                )
                to_drop = list(
                    (
                        await session.execute(
                            select(Room)
                            .join(ChatOwnerGrant, ChatOwnerGrant.room_id == Room.id)
                            .where(
                                ChatOwnerGrant.user_id == user_id,
                                # A room with no creator makes `kept` NULL, not false.
                                ~func.coalesce(kept, false()),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                if not to_join and not to_drop:
                    return
                user = await self._user_store.get(session, user_id)
                assert user is not None
                if to_join:
                    # Marked before joining: a join cut short leaves a mark
                    # the next pass completes or clears, never a membership
                    # that would outlive the agent unmarked.
                    await session.execute(
                        pg_insert(ChatOwnerGrant)
                        .values(
                            [
                                {
                                    "tenant_id": tenant_id,
                                    "user_id": user_id,
                                    "room_id": room.id,
                                }
                                for room in to_join
                            ]
                        )
                        .on_conflict_do_nothing(
                            index_elements=["tenant_id", "user_id", "room_id"]
                        )
                    )
                    await session.commit()
            if client is None:
                client = await self.member_actor(tenant_id, user)
            for room in to_join:
                await self._join(tenant_id, room, client)
            for room in to_drop:
                with tenant_scope(tenant_id):
                    await self._provisioning.kick_user(
                        room.transport_room_id, client.transport_user_id
                    )
            if to_drop:
                async with tenant_session(self.session_factory, tenant_id) as session:
                    await session.execute(
                        delete(ChatOwnerGrant).where(
                            ChatOwnerGrant.user_id == user_id,
                            ChatOwnerGrant.room_id.in_([room.id for room in to_drop]),
                        )
                    )
                    await session.commit()
            logger.info(
                "Agent owner %s: joined %d room(s), left %d",
                user_id,
                len(to_join),
                len(to_drop),
            )
        self._memberships_changed(
            tenant_id, [user_id], [room.id for room in [*to_join, *to_drop]]
        )

    async def sync_rooms(self, tenant_id: str, room_ids: list[str]) -> None:
        """`sync_owned_rooms` for everyone a change to these rooms' agents may
        concern: the owners of their agents and the holders of owner grants,
        each once however many of the rooms concern them. The rooms' other
        members are told too, as gaining or losing their agents can move a
        room into or out of their list."""
        if not room_ids:
            return
        async with tenant_session(self.session_factory, tenant_id) as session:
            owners = set(
                (
                    await session.execute(
                        select(Agent.owner_id)
                        .join(room_agents, room_agents.c.agent_id == Agent.id)
                        .where(
                            room_agents.c.room_id.in_(room_ids),
                            Agent.owner_id.is_not(None),
                        )
                    )
                ).scalars()
            )
            holders = set(
                (
                    await session.execute(
                        select(ChatOwnerGrant.user_id).where(
                            ChatOwnerGrant.room_id.in_(room_ids)
                        )
                    )
                ).scalars()
            )
            members = set(
                (
                    await session.execute(
                        select(Client.user_id)
                        .join(ClientRoom, ClientRoom.client_id == Client.id)
                        .where(
                            ClientRoom.room_id.in_(room_ids),
                            Client.type == MEMBER_CLIENT_TYPE,
                            Client.user_id.is_not(None),
                        )
                    )
                ).scalars()
            )
        # One person's sync failing leaves the others' to run and the rooms'
        # members told; the first failure is raised after.
        failure: Exception | None = None
        for user_id in sorted(
            user_id for user_id in owners | holders if user_id is not None
        ):
            try:
                await self.sync_owned_rooms(tenant_id, user_id)
            except Exception as error:
                logger.exception("Could not sync the chats of user %s", user_id)
                failure = failure or error
        self._memberships_changed(
            tenant_id,
            sorted(user_id for user_id in members if user_id is not None),
            room_ids,
        )
        if failure is not None:
            raise failure

    def on_agent_room_changed(self, listener: Callable[[str, list[str]], None]) -> None:
        """Call `listener(tenant_id, room_ids)` with every room an agent is in
        when its name, display name or icon changes (`room_changes`), so
        whoever shows those rooms reads them again. It must not block."""
        self._agent_room_listeners = (*self._agent_room_listeners, listener)

    def room_changed(self, tenant_id: str, room_id: str, client_ids: list[str]) -> None:
        """A room's own details changed (its name, say): wake the streams of
        the people in it, from a task of its own, so they re-send its summary."""
        self.rooms_changed(tenant_id, [room_id])

    def rooms_changed(self, tenant_id: str, room_ids: list[str]) -> None:
        """`room_changed` for many rooms at once.

        One task per tenant reads the people of every room changed so far, in
        one session and one query; rooms changed while it reads are read
        together next. A burst of changes, one call per room or one call for
        them all, holds one connection per tenant rather than one per room."""
        if not room_ids:
            return
        self._changed_rooms.setdefault(tenant_id, {}).update(dict.fromkeys(room_ids))
        if tenant_id in self._room_wakers:
            return
        task = asyncio.create_task(self._wake_changed_rooms(tenant_id))
        self._room_wakers[tenant_id] = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _wake_changed_rooms(self, tenant_id: str) -> None:
        try:
            while room_ids := list(self._changed_rooms.pop(tenant_id, {})):
                try:
                    await self._room_details_changed(tenant_id, room_ids)
                except Exception:
                    logger.error(
                        "Could not wake the streams of the people of %d changed "
                        "room(s); they re-read them on their next recheck",
                        len(room_ids),
                        exc_info=True,
                    )
        finally:
            del self._room_wakers[tenant_id]

    async def _room_details_changed(self, tenant_id: str, room_ids: list[str]) -> None:
        async with tenant_session(self.session_factory, tenant_id) as session:
            user_ids = (
                await session.execute(
                    select(Client.user_id)
                    .distinct()
                    .join(ClientRoom, ClientRoom.client_id == Client.id)
                    .where(
                        ClientRoom.room_id.in_(room_ids),
                        Client.type == MEMBER_CLIENT_TYPE,
                        Client.user_id.is_not(None),
                    )
                )
            ).scalars()
            members = sorted(user_id for user_id in user_ids if user_id is not None)
        self._memberships_changed(tenant_id, members, room_ids)

    async def agent_changed(self, tenant_id: str, agent_id: str) -> None:
        """Tell everyone who sees a room with this agent that it changed, and
        wake the streams of everyone in a chat with it so they re-send its
        summaries."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            room_ids = list(
                (
                    await session.execute(
                        select(room_agents.c.room_id).where(
                            room_agents.c.agent_id == agent_id
                        )
                    )
                ).scalars()
            )
        for listener in self._agent_room_listeners:
            try:
                listener(tenant_id, room_ids)
            except Exception:
                logger.exception("Agent room listener failed for agent %s", agent_id)
        async with tenant_session(self.session_factory, tenant_id) as session:
            members = (
                await session.execute(
                    select(Client.user_id)
                    .distinct()
                    .join(ClientRoom, ClientRoom.client_id == Client.id)
                    .join(room_agents, room_agents.c.room_id == ClientRoom.room_id)
                    .where(
                        room_agents.c.agent_id == agent_id,
                        Client.type == MEMBER_CLIENT_TYPE,
                        Client.user_id.is_not(None),
                    )
                )
            ).scalars()
            user_ids = sorted(user_id for user_id in members if user_id is not None)
        self._memberships_changed(tenant_id, user_ids, room_ids)

    async def _make_lasting(self, tenant_id: str, user_id: str, room_id: str) -> None:
        async with tenant_session(self.session_factory, tenant_id) as session:
            await session.execute(
                delete(ChatOwnerGrant).where(
                    ChatOwnerGrant.user_id == user_id, ChatOwnerGrant.room_id == room_id
                )
            )
            await session.commit()

    # ── Listing ──────────────────────────────────────────────────────────────

    async def readable_rooms(self, session: AsyncSession, user_id: str) -> list[Room]:
        """All rooms the caller can read: member of, unarchived, tenant role."""
        client = await self.member_client(session, user_id)
        if client is None:
            return []
        result = await session.execute(
            select(Room)
            .join(ClientRoom, ClientRoom.room_id == Room.id)
            .where(
                ClientRoom.client_id == client.id,
                Room.archived_at.is_(None),
            )
            .order_by(Room.created_at)
        )
        return list(result.scalars().all())

    async def stream_rooms(self, session: AsyncSession, user_id: str) -> list[Room]:
        """The caller's member rooms that are chats: unarchived, and holding an
        agent, started in Switch Console, or on no messaging app."""
        return [
            room
            for room, listed in await self.readable_and_listed(session, user_id)
            if listed
        ]

    async def readable_and_listed(
        self, session: AsyncSession, user_id: str
    ) -> list[tuple[Room, bool]]:
        """The caller's member rooms, archived ones included, each with whether
        it is one of `stream_rooms`, in one query."""
        return [
            (room, is_chat and room.archived_at is None)
            for room, is_chat in await self._member_rooms(session, user_id, None)
        ]

    async def readable_and_listed_among(
        self, session: AsyncSession, user_id: str, room_ids: Collection[str]
    ) -> list[tuple[Room, bool]]:
        """`readable_and_listed` for `room_ids` only: what a stream woken by
        those rooms checks, at a cost that does not grow with the caller's
        other rooms."""
        return [
            (room, is_chat and room.archived_at is None)
            for room, is_chat in await self._member_rooms(session, user_id, room_ids)
        ]

    async def member_rooms(
        self,
        session: AsyncSession,
        user_id: str,
        among: Collection[str] | None = None,
    ) -> list[MemberRoom]:
        """The caller's member rooms, archived ones included, oldest first,
        each with whether it is one of `stream_rooms`: ids and one flag, in
        one query, whatever their number. `among` keeps it to those rooms:
        what a stream woken by them checks, at a cost that does not grow with
        the caller's other rooms."""
        client = await self.member_client(session, user_id)
        if client is None:
            return []
        listed = and_(Room.archived_at.is_(None), _is_chat())
        query = (
            select(Room.id, listed)
            .join(ClientRoom, ClientRoom.room_id == Room.id)
            .where(ClientRoom.client_id == client.id)
            .order_by(Room.created_at, Room.id)
        )
        if among is not None:
            query = query.where(any_of(Room.id, among))
        result = await session.execute(query)
        return [MemberRoom(room_id, bool(is_listed)) for room_id, is_listed in result]

    async def rooms_by_id(
        self, session: AsyncSession, room_ids: set[str]
    ) -> dict[str, Room]:
        """The rooms named, in one query; none asked for, none read."""
        if not room_ids:
            return {}
        result = await session.execute(select(Room).where(Room.id.in_(room_ids)))
        return {room.id: room for room in result.scalars()}

    async def archived_chats(self, session: AsyncSession, user_id: str) -> list[Room]:
        """The caller's member rooms that would be in `stream_rooms` but for
        being archived."""
        return [
            room
            for room, is_chat in await self._member_rooms(session, user_id, None)
            if is_chat and room.archived_at is not None
        ]

    async def _member_rooms(
        self, session: AsyncSession, user_id: str, among: Collection[str] | None
    ) -> list[tuple[Room, bool]]:
        """Every room the caller's member client is in, or those of `among`,
        each with whether it is a chat: holding an agent, started in Switch
        Console, or on no messaging app."""
        client = await self.member_client(session, user_id)
        if client is None:
            return []
        query = (
            select(Room, _is_chat())
            .join(ClientRoom, ClientRoom.room_id == Room.id)
            .where(ClientRoom.client_id == client.id)
            .order_by(Room.created_at)
        )
        if among is not None:
            query = query.where(any_of(Room.id, among))
        result = await session.execute(query)
        return [(room, bool(chat)) for room, chat in result.all()]

    async def moved_rooms(
        self, session: AsyncSession, cursors: dict[str, int]
    ) -> set[str]:
        """Of the rooms in `cursors`, those with a row past their cursor."""
        return await self._message_store.rooms_past(session, cursors)

    async def room_activity(
        self, session: AsyncSession, room_id: str
    ) -> tuple[list[AgentSessionActivityItem], list[ApprovalRequest]]:
        """The room's turn steps and approval requests (every state) within retention."""
        since = datetime.now(UTC) - ACTIVITY_RETENTION
        return (
            await self._activity_store.for_room(session, room_id, since),
            await self._approval_store.for_room(session, room_id, since),
        )

    async def turn_items(
        self, session: AsyncSession, agent_id: str, session_id: str, turn_id: str
    ) -> list[AgentSessionActivityItem]:
        return await self._activity_store.turn(session, agent_id, session_id, turn_id)

    async def turn_item(
        self,
        session: AsyncSession,
        agent_id: str,
        session_id: str,
        turn_id: str,
        item_id: str,
    ) -> AgentSessionActivityItem | None:
        return await session.get(
            AgentSessionActivityItem,
            (require_tenant_id(), agent_id, session_id, turn_id, item_id),
        )

    async def reads_room(
        self, session: AsyncSession, tenant_id: str, user_id: str, room_id: str | None
    ) -> tuple[bool, bool]:
        """Whether the user still holds a role in the tenant, and whether they
        may read `room_id` now (`readable_rooms`, for that one room), in one
        query. A step outside any room is read by nobody here."""
        member = exists().where(
            TenantMember.tenant_id == tenant_id, TenantMember.user_id == user_id
        )
        reads = (
            exists().where(
                ClientRoom.room_id == room_id,
                ClientRoom.client_id == Client.id,
                Client.user_id == user_id,
                Client.type == MEMBER_CLIENT_TYPE,
                Room.id == room_id,
                Room.archived_at.is_(None),
            )
            if room_id is not None
            else false()
        )
        row = (await session.execute(select(member, reads))).one()
        return bool(row[0]), bool(row[0] and row[1])

    async def approval(
        self, session: AsyncSession, agent_id: str, session_id: str, request_id: str
    ) -> ApprovalRequest | None:
        return await self._approval_store.get(
            session, agent_id, session_id, request_id, for_update=False
        )

    async def removal_reason(
        self, session: AsyncSession, user_id: str, room_id: str
    ) -> RemovalReason:
        """Why a room left `stream_rooms`: the caller lost it ("access") or is
        still a member of a live room that no longer qualifies ("unlisted")."""
        room = await self._room_store.get(session, room_id)
        if room is None or room.archived_at is not None:
            return "access"
        client = await self.member_client(session, user_id)
        if client is None or not await self._is_in_room(session, client.id, room_id):
            return "access"
        return "unlisted"

    async def page_chats(
        self,
        session: AsyncSession,
        user_id: str,
        *,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> list[Room]:
        """`stream_rooms`, oldest first, past `after` (a room's creation and
        id): `limit` rooms and one more, so the caller knows whether a page
        follows. The ones the caller hid are still in it
        (`hidden_with_nothing_since`)."""
        client = await self.member_client(session, user_id)
        if client is None:
            return []
        stmt = (
            select(Room)
            .join(ClientRoom, ClientRoom.room_id == Room.id)
            .where(
                ClientRoom.client_id == client.id,
                Room.archived_at.is_(None),
                _is_chat(),
            )
        )
        if after is not None:
            created, room_id = after
            stmt = stmt.where(
                or_(
                    Room.created_at > created,
                    and_(Room.created_at == created, Room.id > room_id),
                )
            )
        result = await session.execute(
            stmt.order_by(Room.created_at, Room.id).limit(limit + 1)
        )
        return list(result.scalars().all())

    async def hidden_with_nothing_since(
        self, session: AsyncSession, user_id: str, room_ids: list[str]
    ) -> set[str]:
        """Of `room_ids`, the ones the caller hid with nothing said since, in
        one query whatever their number."""
        if not room_ids:
            return set()
        last_shown = (
            select(Message.seq)
            .where(
                Message.room_id == ChatHidden.room_id,
                Message.event_type.in_(SHOWN_EVENT_TYPES),
            )
            .order_by(Message.seq.desc())
            .limit(1)
            .correlate(ChatHidden)
            .scalar_subquery()
        )
        result = await session.execute(
            select(ChatHidden.room_id).where(
                ChatHidden.user_id == user_id,
                ChatHidden.room_id.in_(room_ids),
                func.coalesce(last_shown, 0) <= ChatHidden.hidden_through_seq,
            )
        )
        return set(result.scalars().all())

    async def page(
        self, session: AsyncSession, room_id: str, before_seq: int | None, limit: int
    ) -> tuple[list[Message], int, bool]:
        """Messages before `before_seq` (newest first, returned oldest first),
        the room's head position, and whether older messages remain."""
        return await self._paged(
            session, room_id, Message.room_id == room_id, before_seq, limit
        )

    async def _paged(
        self,
        session: AsyncSession,
        room_id: str,
        where: ColumnElement[bool],
        before_seq: int | None,
        limit: int,
    ) -> tuple[list[Message], int, bool]:
        query = select(Message).where(where, Message.event_type.in_(SHOWN_EVENT_TYPES))
        if before_seq is not None:
            query = query.where(Message.seq < before_seq)
        rows = list(
            (await session.execute(query.order_by(Message.seq.desc()).limit(limit + 1)))
            .scalars()
            .all()
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        rows.reverse()
        return rows, await self._message_store.head_seq(session, room_id), has_more

    async def thread_page(
        self,
        session: AsyncSession,
        room: Room,
        root_id: str,
        before_seq: int | None,
        limit: int,
    ) -> tuple[list[Message], int, bool]:
        """`page` for the replies in one thread of this room, the root not
        among them. A reply's id names its thread's root."""
        found = await self._message_store.list_by_transport_event_ids(
            session, room.id, [root_id]
        )
        if not found:
            raise ChatError(
                404, "THREAD_NOT_FOUND", "That message is not in this chat."
            )
        root = found[0].thread_root_event_id or found[0].transport_event_id
        return await self._paged(
            session,
            room.id,
            and_(Message.room_id == room.id, Message.thread_root_event_id == root),
            before_seq,
            limit,
        )

    async def read_position(
        self, session: AsyncSession, user_id: str, room_id: str
    ) -> int:
        """How far the user has read the room (set to its head as they joined),
        or its head when nothing is recorded."""
        seq = await session.scalar(
            select(ChatRead.read_through_seq).where(
                ChatRead.user_id == user_id, ChatRead.room_id == room_id
            )
        )
        return seq if seq is not None else await self.head_seq(session, room_id)

    async def head_seq(self, session: AsyncSession, room_id: str) -> int:
        return await self._message_store.head_seq(session, room_id)

    async def messages_after(
        self, session: AsyncSession, room_id: str, after_seq: int, limit: int
    ) -> list[Message]:
        """Every row after `after_seq`, conversation or not, oldest first."""
        return await self._message_store.list_for_room(
            session, room_id, after_seq=after_seq, limit=limit
        )

    async def members(
        self, session: AsyncSession, room: Room
    ) -> list[tuple[User, bool]]:
        result = await session.execute(
            select(User)
            .join(Client, Client.user_id == User.id)
            .join(ClientRoom, ClientRoom.client_id == Client.id)
            .where(
                ClientRoom.room_id == room.id,
                Client.type == MEMBER_CLIENT_TYPE,
                Client.tenant_id == room.tenant_id,
            )
            .order_by(User.name)
        )
        return [(user, user.id == room.owner_id) for user in result.scalars().all()]

    async def media(self, session: AsyncSession, room: Room, uri: str) -> MediaBlob:
        """The bytes behind `uri`, only when a message in this room carries it."""
        carried = await session.scalar(
            select(
                exists().where(
                    MessageAttachment.uri == uri,
                    MessageAttachment.message_id == Message.id,
                    Message.room_id == room.id,
                )
            )
        )
        blob = await self._media_store.get(session, uri) if carried else None
        if blob is None:
            raise ChatError(404, "MEDIA_NOT_FOUND", "No such file in this chat.")
        return blob

    # ── Joining and leaving ──────────────────────────────────────────────────

    async def _join(self, tenant_id: str, room: Room, client: Client) -> None:
        """Put the member client in the room; already in is success."""
        with tenant_scope(tenant_id):
            await self._provisioning.invite_to_room(
                room.transport_room_id, client.transport_user_id
            )

    async def _require_tenant_member(
        self, session: AsyncSession, tenant_id: str, user_id: str
    ) -> User:
        user = await self._user_store.get(session, user_id)
        if user is None or not await self.has_tenant_role(session, tenant_id, user_id):
            raise ChatError(
                422,
                "NOT_A_TENANT_MEMBER",
                "That person is not a member of this workspace.",
            )
        if is_bootstrap_owner(user):
            raise ChatError(422, "NOT_A_PERSON", "That account can't join chats.")
        return user

    async def require_can_join(self, tenant_id: str, user_id: str) -> None:
        """Raise the ChatError `add_member` would refuse this person with, for
        a caller that must know before it makes the room."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            await self._require_tenant_member(session, tenant_id, user_id)

    async def _make_group(
        self,
        session: AsyncSession,
        room: Room,
        trigger: Literal["person_added", "agent_added"],
    ) -> None:
        """Turn a Switch Console direct chat into a group, for good.

        Written in the transaction that adds the person or agent, with the
        room row locked, so no message routes as direct once the room has
        them and a failed add leaves the chat as it was. A bridged room's
        type is its platform's and is never touched.
        """
        if room.channel_type != "direct" or "chat_operation_id" not in (
            room.metadata_ or {}
        ):
            return
        await session.execute(
            update(Room)
            .where(Room.id == room.id, Room.channel_type == "direct")
            .values(channel_type="channel_private")
        )
        room.channel_type = "channel_private"
        emit_after_commit(
            session,
            self._telemetry,
            "console_chat_became_group",
            {"trigger": trigger, "age_days": age_days(room.created_at)},
        )

    @staticmethod
    def _member_properties(
        room: Room, member_kind: Literal["person", "agent"]
    ) -> dict[str, str | bool]:
        """What `console_member_added` and `console_member_removed` share."""
        return {
            "member_kind": member_kind,
            "channel_type": normalise_channel_type(room.channel_type),
            "console_chat": is_console_chat(room),
        }

    @staticmethod
    def _list_properties(room: Room) -> dict[str, str | bool | float | None]:
        """What `console_room_hidden` and `console_room_shown` carry."""
        return {
            "channel_type": normalise_channel_type(room.channel_type),
            "age_days": age_days(room.created_at),
            "console_chat": is_console_chat(room),
        }

    async def add_member(
        self, tenant_id: str, actor: User, room_id: str, target_user_id: str
    ) -> Room:
        """Switch Console's Add: `admit_member`, reported as a Console add,
        and told in the room unless they added themselves."""
        room, newly = await self._admit(
            tenant_id,
            actor,
            room_id,
            target_user_id,
            announce=actor.id != target_user_id,
        )
        if newly:
            emit_safely(
                self._telemetry,
                "console_member_added",
                self._member_properties(room, "person"),
            )
        return room

    async def admit_member(
        self, tenant_id: str, actor: User, room_id: str, target_user_id: str
    ) -> Room:
        """Put a tenant member in a room for someone in it, with the checks
        Console's Add makes, but not reported as one: a template or an agent's
        tool putting the person a room was made for in it."""
        room, _ = await self._admit(
            tenant_id, actor, room_id, target_user_id, announce=False
        )
        return room

    async def _admit(
        self,
        tenant_id: str,
        actor: User,
        room_id: str,
        target_user_id: str,
        *,
        announce: bool,
    ) -> tuple[Room, bool]:
        async with tenant_session(self.session_factory, tenant_id) as session:
            room = await self._visible_room(session, tenant_id, actor, room_id)
            await self._require_participant(session, actor, room)
            target = await self._require_tenant_member(
                session, tenant_id, target_user_id
            )
        return await self._join_person(tenant_id, room.id, target, announce=announce)

    async def join_member(
        self, tenant_id: str, room_id: str, target: User, *, announce: bool
    ) -> Room:
        """Put a tenant member's member client in the room, with no check on
        who asks: the caller has already authorised the join."""
        room, _ = await self._join_person(tenant_id, room_id, target, announce=announce)
        return room

    async def _join_person(
        self, tenant_id: str, room_id: str, target: User, *, announce: bool
    ) -> tuple[Room, bool]:
        """`join_member`, and whether the person was not in the room before.
        Only an add from Console is a `console_member_added`; people named when
        a room is made elsewhere are only a `room_users_added`. With
        `announce`, the room is told of someone new to it
        (`RoomService.tell_added`), after they start reading, so the line is
        unread to them too."""
        target_user_id = target.id
        client = await self.member_actor(tenant_id, target)
        async with tenant_session(self.session_factory, tenant_id) as session:
            room = await self._locked_room(session, room_id)
            already_in = await self._is_in_room(session, client.id, room.id)
            # The creator is the direct chat's own person; anyone else makes a group.
            if target_user_id not in (room.created_by, room.owner_id):
                await self._make_group(session, room, "person_added")
            with tenant_scope(tenant_id):
                joined = await self._provisioning.record_join(
                    session, room.transport_room_id, client.transport_user_id
                )
            await self._start_reading(session, room.id, [target_user_id])
            await session.commit()
        joined()
        if not already_in:
            emit_safely(self._telemetry, "room_users_added", {"user_count": 1})
        await self._make_lasting(tenant_id, target_user_id, room.id)
        async with tenant_session(self.session_factory, tenant_id) as session:
            member_ids = [member.id for member, _ in await self.members(session, room)]
        self._memberships_changed(tenant_id, member_ids, [room.id])
        if announce and not already_in:
            await self._room_service.tell_added(room, [target.name])
        return room, not already_in

    async def join_people(
        self,
        tenant_id: str,
        room_id: str,
        *,
        user_names: list[str],
        user_ids: list[str],
        announce: bool,
    ) -> list[str]:
        """Put people in a room that has no messaging app, for a caller already
        authorised to say who is in it. Returns the names that did not make it.
        `announce` tells the room of each one new to it.

        A name is a tenant member's Switch name or email, exactly; one that
        matches nobody, or more than one person, is returned rather than
        guessed. `user_ids` are people the room is for without being named —
        its creator — and are skipped when they are not a person in the tenant.
        """
        async with tenant_session(self.session_factory, tenant_id) as session:
            members = [
                user
                for user in (
                    await session.execute(
                        select(User)
                        .join(TenantMember, TenantMember.user_id == User.id)
                        .where(TenantMember.tenant_id == tenant_id)
                    )
                ).scalars()
                if not is_bootstrap_owner(user)
            ]
        targets = {user.id: user for user in members if user.id in user_ids}
        unresolved: list[str] = []
        for name in user_names:
            matches = [
                user
                for user in members
                if user.name == name or user.email.lower() == name.lower()
            ]
            if len(matches) == 1:
                targets[matches[0].id] = matches[0]
            else:
                unresolved.append(name)
        for user in targets.values():
            await self.join_member(tenant_id, room_id, user, announce=announce)
        return unresolved

    async def remove_people(
        self, tenant_id: str, room_id: str, *, user_names: list[str], removed_by: str
    ) -> list[str]:
        """Take people out of a room that has no messaging app, for a caller
        already authorised to. Each is one of the room's people, named by
        their Switch name or email in any case. Returns the names nobody in
        the room goes by, or more than one person does.

        Raises ValueError, taking nobody out, when someone named owns an
        agent in the room: they stay in it while the agent does."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            room = await self._room(session, tenant_id, room_id)
            people = [person for person, _ in await self.members(session, room)]
            leaving: dict[str, tuple[User, Client]] = {}
            missed: list[str] = []
            for name in dict.fromkeys(user_names):
                wanted = name.strip().removeprefix("@").casefold()
                named = [
                    person
                    for person in people
                    if wanted in (person.name.casefold(), person.email.casefold())
                ]
                client = (
                    await self.member_client(session, named[0].id)
                    if len(named) == 1
                    else None
                )
                if client is None:
                    missed.append(name)
                    continue
                if await self.joins_as_owner(session, named[0].id, room.id):
                    raise ValueError(
                        f"{named[0].name} owns an agent in this room, so they "
                        "stay in it while the agent does. Nobody was removed."
                    )
                leaving[named[0].id] = (named[0], client)
        for _person, client in leaving.values():
            with tenant_scope(tenant_id):
                removed = await self._provisioning.kick_user(
                    room.transport_room_id,
                    client.transport_user_id,
                    removed_by=removed_by,
                )
            if removed is not False:
                emit_safely(self._telemetry, "room_users_removed", {"user_count": 1})
        return missed

    async def remove_member(
        self, tenant_id: str, actor: User, room_id: str, target_user_id: str
    ) -> None:
        async with tenant_session(self.session_factory, tenant_id) as session:
            if actor.id == target_user_id:
                room, client = await self.require_member(
                    session, tenant_id, actor, room_id
                )
            else:
                room = await self._visible_room(session, tenant_id, actor, room_id)
                self._require_manager(actor, room)
                found = await self.member_client(session, target_user_id)
                if found is None or not await self._is_in_room(
                    session, found.id, room.id
                ):
                    return
                client = found
            if await self.joins_as_owner(session, target_user_id, room.id):
                raise ChatError(
                    409,
                    "AGENT_OWNER",
                    (
                        "You own an agent in this chat, so you stay in it while "
                        "the agent does. You can remove it from your list instead."
                    )
                    if actor.id == target_user_id
                    else (
                        "They own an agent in this chat, so they stay in it "
                        "while the agent does."
                    ),
                )
        with tenant_scope(tenant_id):
            removed = await self._provisioning.kick_user(
                room.transport_room_id, client.transport_user_id
            )
        # Two overlapping requests both pass the membership check above; only
        # the one whose kick took the person out reports it.
        if removed is not False:
            emit_safely(
                self._telemetry,
                "console_member_removed",
                {
                    **self._member_properties(room, "person"),
                    "left": actor.id == target_user_id,
                },
            )
            emit_safely(
                self._telemetry,
                "room_users_removed",
                {"user_count": 1, "removed_by_kind": "user"},
            )
        await self._make_lasting(tenant_id, target_user_id, room.id)
        async with tenant_session(self.session_factory, tenant_id) as session:
            member_ids = [member.id for member, _ in await self.members(session, room)]
        self._memberships_changed(tenant_id, [target_user_id, *member_ids], [room.id])

    async def add_agent(
        self, tenant_id: str, actor: User, room_id: str, agent_id: str
    ) -> Room:
        """Anyone in the room, and only an agent they may use in it. Already
        in is success. A second agent makes a direct chat a group."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            room = await self._visible_room(session, tenant_id, actor, room_id)
            await self._require_participant(session, actor, room)
            await self._require_may_use_agent(
                session,
                tenant_id,
                actor,
                agent_id,
                room_id=room.id,
                group_id=room.group_id,
            )
            if agent_id in await self._room_store.get_agent_ids(session, room.id):
                return room
        with tenant_scope(tenant_id):
            added = await self._room_service.add_agents_to_room(
                room.id,
                agent_ids=[agent_id],
                with_agents=lambda session: self.group_if_several_agents(session, room),
            )
        async with tenant_session(self.session_factory, tenant_id) as session:
            room = await self._room(session, tenant_id, room_id)
        # Of two overlapping adds of the agent, only the one that put it in.
        if added:
            emit_safely(
                self._telemetry,
                "console_member_added",
                self._member_properties(room, "agent"),
            )
        return room

    async def _locked_room(self, session: AsyncSession, room_id: str) -> Room:
        """The room row, locked against another membership change until this
        transaction ends. `FOR NO KEY UPDATE`, which the key-share lock an
        insert referencing the room takes does not conflict with."""
        locked = await session.scalar(
            select(Room)
            .where(Room.id == room_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        assert locked is not None
        return locked

    async def group_if_several_agents(self, session: AsyncSession, room: Room) -> None:
        """`_make_group` once the room holds more than one agent, in the
        transaction that added the agent. The room row is locked before counting, so a
        concurrent add counts this one's agent once this one commits."""
        locked = await self._locked_room(session, room.id)
        if len(await self._room_store.get_agent_ids(session, room.id)) > 1:
            await self._make_group(session, locked, "agent_added")

    async def remove_agent(
        self, tenant_id: str, actor: User, room_id: str, agent_id: str
    ) -> None:
        """Manager only, with no check on using the agent, so an unwanted
        agent can always be taken out. Already gone is success."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            room = await self._visible_room(session, tenant_id, actor, room_id)
            self._require_manager(actor, room)
            if agent_id not in await self._room_store.get_agent_ids(session, room.id):
                return
        with tenant_scope(tenant_id):
            removed = await self._room_service.remove_agents_from_room(
                room.id, [agent_id]
            )
        # Of two overlapping removals, only the one that took it out.
        if removed:
            emit_safely(
                self._telemetry,
                "console_member_removed",
                {**self._member_properties(room, "agent"), "left": False},
            )

    async def archive(self, tenant_id: str, user: User, room_id: str) -> None:
        async with tenant_session(self.session_factory, tenant_id) as session:
            room, _ = await self.require_member(session, tenant_id, user, room_id)
            self._require_manager(user, room)
            member_ids = [member.id for member, _ in await self.members(session, room)]
        with tenant_scope(tenant_id):
            await self._room_service.set_room_archived(
                room.id, True, acting_user_id=user.id
            )
        self._memberships_changed(tenant_id, member_ids, [room.id])

    async def unarchive(self, tenant_id: str, user: User, room_id: str) -> None:
        async with tenant_session(self.session_factory, tenant_id) as session:
            room, _ = await self.require_member(session, tenant_id, user, room_id)
            self._require_manager(user, room)
            member_ids = [member.id for member, _ in await self.members(session, room)]
        try:
            with tenant_scope(tenant_id):
                await self._room_service.set_room_archived(
                    room.id, False, acting_user_id=user.id
                )
        except QuotaExceeded as exc:
            raise ChatError(422, "CHAT_NOT_UNARCHIVED", str(exc)) from exc
        self._memberships_changed(tenant_id, member_ids, [room.id])

    async def _start_reading(
        self, session: AsyncSession, room_id: str, user_ids: list[str]
    ) -> None:
        """Mark the room read up to its head for people joining it, so what
        was said before they arrived is not unread to them."""
        await self._read_through(
            session,
            room_id,
            user_ids,
            await self._message_store.head_seq(session, room_id),
        )

    async def _read_through(
        self, session: AsyncSession, room_id: str, user_ids: list[str], seq: int
    ) -> None:
        if not user_ids:
            return
        insert = pg_insert(ChatRead).values(
            [
                {
                    "tenant_id": require_tenant_id(),
                    "user_id": user_id,
                    "room_id": room_id,
                    "read_through_seq": seq,
                }
                for user_id in user_ids
            ]
        )
        await session.execute(
            insert.on_conflict_do_update(
                index_elements=["tenant_id", "user_id", "room_id"],
                set_={
                    "read_through_seq": func.greatest(
                        ChatRead.read_through_seq, insert.excluded.read_through_seq
                    ),
                    "updated_at": func.now(),
                },
            )
        )

    async def mark_read(
        self, tenant_id: str, user: User, room_id: str, seq: int
    ) -> None:
        """The caller has been shown the room up to `seq`. Never moves their
        place back; a position past the room's head is refused."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            room, _ = await self.require_member(session, tenant_id, user, room_id)
            if seq < 0 or seq > await self._message_store.head_seq(session, room.id):
                raise ChatError(
                    422, "SEQ_OUT_OF_RANGE", "That position is not in this chat."
                )
            await self._read_through(session, room.id, [user.id], seq)
            await session.commit()
        self._memberships_changed(tenant_id, [user.id], [room.id])

    async def set_hidden(
        self, tenant_id: str, user: User, room_id: str, hidden: bool
    ) -> None:
        async with tenant_session(self.session_factory, tenant_id) as session:
            room, _ = await self.require_member(session, tenant_id, user, room_id)
            head = await self._message_store.head_seq(session, room.id)
            # Hidden until something new is said: a row behind the head is a
            # chat already back on the list.
            hidden_through = await session.scalar(
                select(ChatHidden.hidden_through_seq).where(
                    ChatHidden.user_id == user.id, ChatHidden.room_id == room.id
                )
            )
            was_hidden = hidden_through is not None and hidden_through >= head
            if hidden and not was_hidden:
                emit_after_commit(
                    session,
                    self._telemetry,
                    "console_room_hidden",
                    self._list_properties(room),
                )
            elif was_hidden and not hidden:
                emit_after_commit(
                    session,
                    self._telemetry,
                    "console_room_shown",
                    self._list_properties(room),
                )
            if hidden:
                through = head
                await session.execute(
                    pg_insert(ChatHidden)
                    .values(
                        tenant_id=tenant_id,
                        user_id=user.id,
                        room_id=room.id,
                        hidden_through_seq=through,
                    )
                    .on_conflict_do_update(
                        index_elements=["tenant_id", "user_id", "room_id"],
                        set_={"hidden_through_seq": through},
                    )
                )
            else:
                await session.execute(
                    delete(ChatHidden).where(
                        ChatHidden.user_id == user.id, ChatHidden.room_id == room.id
                    )
                )
            await session.commit()

    # ── Operations ───────────────────────────────────────────────────────────

    async def _operation(
        self, session: AsyncSession, user_id: str, request_id: str
    ) -> ChatOperation | None:
        return await session.get(
            ChatOperation, (require_tenant_id(), user_id, request_id)
        )

    @staticmethod
    def _require_same(operation: ChatOperation, kind: str, payload_hash: str) -> None:
        if operation.kind != kind or operation.payload_hash != payload_hash:
            raise ChatError(
                409,
                "REQUEST_REUSED",
                "This request id was already used for a different request.",
            )

    async def _claim(
        self,
        session: AsyncSession,
        *,
        tenant_id: str,
        user_id: str,
        request_id: str,
        kind: str,
        payload_hash: str,
        state: str,
        room_id: str | None,
    ) -> bool:
        """Insert the operation row; False when one already holds the key.

        A concurrent attempt with the same key waits here for the first to
        commit or roll back, so at most one of them goes on to act.
        """
        claimed = await session.scalar(
            pg_insert(ChatOperation)
            .values(
                tenant_id=tenant_id,
                user_id=user_id,
                request_id=request_id,
                kind=kind,
                payload_hash=payload_hash,
                state=state,
                room_id=room_id,
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "user_id", "request_id"]
            )
            .returning(ChatOperation.request_id)
        )
        return claimed is not None

    async def _require_may_use_agent(
        self,
        session: AsyncSession,
        tenant_id: str,
        user: User,
        agent_id: str,
        *,
        room_id: str,
        group_id: str | None,
    ) -> Agent:
        """The agent, if the user may address it themselves in `room_id`.

        The rule the platform applies when it speaks for a person. Asked
        before a new room exists, `room_id` is "": a rule naming particular
        rooms admits nobody into a new one. No claimed platform account is
        consulted.
        """
        agent = await self._agent_store.get(session, agent_id)
        if agent is None or agent.tenant_id != tenant_id:
            raise ChatError(404, "AGENT_NOT_FOUND", "Agent not found.")
        if not _may_use(agent, user, room_id=room_id, group_id=group_id):
            raise ChatError(
                403, "AGENT_NOT_ALLOWED", "You may not chat with this agent here."
            )
        return agent

    async def agent_candidates(
        self,
        session: AsyncSession,
        tenant_id: str,
        user: User,
        room_id: str | None,
        new_group_id: str | None = None,
    ) -> list[str]:
        """The ids of the agents the user could add: to a new chat when
        `room_id` is None, filed in `new_group_id` if given, else to that
        room, which they must be in, less the agents already in it. The rule
        `_require_may_use_agent` applies."""
        target_room_id, present = "", set[str]()
        group_id = new_group_id if room_id is None else None
        if room_id is not None:
            room = await self._visible_room(session, tenant_id, user, room_id)
            await self._require_participant(session, user, room)
            target_room_id, group_id = room.id, room.group_id
            present = set(await self._room_store.get_agent_ids(session, room.id))
        agents = (
            await session.execute(
                select(Agent).where(Agent.tenant_id == tenant_id).order_by(Agent.name)
            )
        ).scalars()
        return [
            agent.id
            for agent in agents
            if agent.id not in present
            and _may_use(agent, user, room_id=target_room_id, group_id=group_id)
        ]

    def _operation_id(self, tenant_id: str, user_id: str, request_id: str) -> str:
        return str(uuid.uuid5(_CHATS_NAMESPACE, f"{tenant_id}:{user_id}:{request_id}"))

    async def create_chat(
        self,
        tenant_id: str,
        user: User,
        *,
        agent_ids: list[str],
        member_user_ids: list[str],
        name: str | None,
        request_id: str,
        greeting: str | None,
        kind: Literal["group"] | None,
        bridge_id: str | None,
        resume_only: bool,
        announce_room_id: str | None,
        description: str | None = None,
        instructions: str | None = None,
        group_id: str | None = None,
        read_visibility: str | None = None,
        write_visibility: str | None = None,
    ) -> Room:
        """A private room with the agents and members, owned by and joined by
        the user.

        One agent and no other member makes a direct room, which addresses
        the agent without a mention, unless `kind` asks for a group. Anything
        else is a group (a private channel), where a message names the agents
        it is for. Every agent must
        be one the user may address; every member a member of the workspace.

        Retrying with the same request id finishes whatever an earlier attempt
        left undone: the room is found by the operation id stamped on it, and
        the agents' and the user's memberships are re-applied.

        `greeting` is what the agent says as it joins, in place of its usual
        one-liner: its first words, written for it (switch-buddy's welcome).
        Only for a direct chat with one of the user's own agents.

        `bridge_id` makes the direct chat a private channel on that bridge
        between the user's own linked account there and the agent.

        `resume_only` only finishes a create this request id already started;
        when it started none, nothing is made and the chat is 404.

        `announce_room_id`, with a `bridge_id`, is the caller's direct chat
        with the agent in Switch (switch-buddy's Welcome chat): once the
        channel is made, the agent posts a link to it there.

        `description` and `instructions` are the room's own, as a room made
        on a messaging app takes them; none leaves the description naming who
        is in the chat. `group_id` files the room in a room group, which only
        a workspace admin may do, and the agents are checked as addressed in
        that group. `read_visibility` and `write_visibility`, given together,
        say who may see and change the room; none leaves it private.
        """
        _require_client_id("requestId", request_id)
        member_user_ids = sorted(set(member_user_ids) - {user.id})
        description = (description or "").strip() or None
        instructions = (instructions or "").strip() or None
        if (read_visibility is None) != (write_visibility is None):
            raise ChatError(
                422,
                "ACCESS_INCOMPLETE",
                "Give readVisibility and writeVisibility together.",
            )
        if read_visibility is not None and write_visibility is not None:
            try:
                validate_visibility_pair(read_visibility, write_visibility)
            except ValueError as exc:
                raise ChatError(422, "BAD_ACCESS", str(exc)) from exc
        direct = kind != "group" and len(agent_ids) == 1 and not member_user_ids
        if bridge_id is not None and not direct:
            raise ChatError(
                422,
                "BRIDGED_CHAT_NEEDS_ONE_AGENT",
                "A chat on a bridge is a direct chat with one agent and nobody else.",
            )
        if announce_room_id is not None and bridge_id is None:
            raise ChatError(
                422,
                "ANNOUNCE_NEEDS_BRIDGE",
                "Only a chat on a bridge is announced in another chat.",
            )
        if greeting is not None:
            if len(agent_ids) != 1 or kind == "group":
                raise ChatError(
                    422,
                    "GREETING_NEEDS_ONE_AGENT",
                    "Only a direct chat with one agent opens with its greeting.",
                )
            if not greeting.strip():
                raise ChatError(422, "EMPTY_MESSAGE", "The greeting is empty.")
            if len(greeting) > GREETING_MAX_CHARS:
                raise ChatError(
                    422,
                    "GREETING_TOO_LONG",
                    f"A greeting is at most {GREETING_MAX_CHARS} characters.",
                )
        request: dict[str, object] = (
            {"agentId": agent_ids[0], "name": name}
            if len(agent_ids) == 1 and greeting is None
            else {"agentId": agent_ids[0], "name": name, "greeting": greeting}
            if len(agent_ids) == 1
            else {"agentIds": agent_ids, "name": name}
        )
        if member_user_ids:
            request["memberUserIds"] = member_user_ids
        # Only when given, so a request without it hashes as it always has.
        if kind is not None:
            request["kind"] = kind
        if bridge_id is not None:
            # The greeting's text changes between app versions; a retry must
            # still match the request it repeats.
            request.pop("greeting", None)
            request["bridgeId"] = bridge_id
        # The room's own settings, each only when given, for the same reason.
        for key, value in (
            ("description", description),
            ("instructions", instructions),
            ("groupId", group_id),
            ("readVisibility", read_visibility),
            ("writeVisibility", write_visibility),
        ):
            if value is not None:
                request[key] = value
        payload_hash = _hash(request)
        async with self._lock("create", tenant_id, user.id):
            async with tenant_session(self.session_factory, tenant_id) as session:
                operation = await self._operation(session, user.id, request_id)
                if operation is None and resume_only:
                    raise ChatError(
                        404,
                        "NO_SUCH_OPERATION",
                        "No chat was started with this request id, so there is none to resume.",
                    )
                if operation is not None:
                    self._require_same(operation, "create_chat", payload_hash)
                    if operation.state == "done" and operation.room_id is not None:
                        room, _ = await self.require_member(
                            session, tenant_id, user, operation.room_id
                        )
                        return room
                is_admin = await self.administers(session, tenant_id, user)
                if group_id is not None:
                    # Before the agents, so a refusal does not say which groups exist.
                    if not is_admin:
                        raise ChatError(
                            403,
                            "GROUP_FILING_NOT_ALLOWED",
                            "Only a workspace admin can put a room in a room group.",
                        )
                    group = await session.get(RoomGroup, group_id)
                    # Another workspace's group is no group here, however the session is scoped.
                    if group is None or group.tenant_id != tenant_id:
                        raise ChatError(404, "GROUP_NOT_FOUND", "No such room group.")
                agents = [
                    await self._require_may_use_agent(
                        session,
                        tenant_id,
                        user,
                        agent_id,
                        room_id="",
                        group_id=group_id,
                    )
                    for agent_id in agent_ids
                ]
                members = [
                    await self._require_tenant_member(session, tenant_id, member_id)
                    for member_id in member_user_ids
                ]
                if announce_room_id is not None:
                    await self._require_announce_room(
                        session, tenant_id, user, announce_room_id, agents[0].id
                    )
                if greeting is not None and agents[0].owner_id != user.id:
                    raise ChatError(
                        403,
                        "NOT_AGENT_OWNER",
                        "Only the agent's owner can give it a greeting.",
                    )
                linked = (
                    await self._linked_account(session, user.id, bridge_id)
                    if bridge_id is not None
                    else None
                )
                bridged_description: str | None = None
                if bridge_id is not None:
                    bridge = await session.get(CollaborationBridge, bridge_id)
                    assert bridge is not None  # _linked_account found it
                    agent_label = agents[0].display_name or agents[0].name
                    if name is None:
                        name = f"{agent_label} · {bridge.display_name}"
                    # What the room is, for Console's room details and for
                    # the run trace a later kickoff repeats: a channel on the
                    # platform, or the person's chat with its app (Teams), not
                    # a Switch Console chat.
                    platform = messaging_platforms.lookup(bridge.type)
                    label = platform.display_name if platform else bridge.display_name
                    adapter = self._collab_lifecycle.get_adapter(bridge_id)
                    bridged_description = (
                        f"{label} chat with {agent_label}"
                        if adapter is not None
                        and not adapter.dm_channel_is_private_channel
                        else f"Private {label} channel with {agent_label}"
                    )
                if operation is None:
                    claimed = await self._claim(
                        session,
                        tenant_id=tenant_id,
                        user_id=user.id,
                        request_id=request_id,
                        kind="create_chat",
                        payload_hash=payload_hash,
                        state="pending",
                        room_id=None,
                    )
                    await session.commit()
                    if not claimed:
                        # The same request id, claimed first elsewhere: it has to
                        # be the same request before anything is done for it.
                        operation = await self._operation(session, user.id, request_id)
                        assert operation is not None
                        self._require_same(operation, "create_chat", payload_hash)
                        if operation.state == "done" and operation.room_id is not None:
                            room, _ = await self.require_member(
                                session, tenant_id, user, operation.room_id
                            )
                            return room
            operation_id = self._operation_id(tenant_id, user.id, request_id)
            async with self._provisioning_one_at_a_time(tenant_id, operation_id):
                async with tenant_session(self.session_factory, tenant_id) as session:
                    found = await self._room_of_operation(session, operation_id)
                if found is None:
                    names = ", ".join(
                        [agent.name for agent in agents]
                        + [member.name for member in members]
                    )
                    try:
                        # shortcut: a crash or lost Slack response after the channel exists but before the room is saved leaves an orphan channel and a retry makes a second one; add adoption if this shows up.
                        created = await self._room_service.create_room(
                            RoomCreateConfig(
                                name=name or "New Chat",
                                description=description
                                or bridged_description
                                or (
                                    f"Switch Console chat with {names}"
                                    if names
                                    else "Switch Console chat"
                                ),
                                instructions=instructions,
                                group_id=group_id,
                                acting_is_admin=is_admin,
                                agent_ids=[agent.id for agent in agents],
                                channel_type="direct" if direct else "channel_private",
                                internal_only=bridge_id is None,
                                bridge_id=bridge_id,
                                user_names=[linked[0]] if linked else None,
                                user_external_id=linked[1] if linked else None,
                                created_by=user.id,
                                owner_id=user.id,
                                read_visibility=read_visibility or "private",
                                acting_user_id=user.id,
                                created_by_kind="user",
                                chat_operation_id=operation_id,
                                agent_greeting=(
                                    {"agent_id": agents[0].id, "body": greeting}
                                    if greeting is not None
                                    else None
                                ),
                            )
                        )
                        room = created.room
                    except ChannelInUse as exc:
                        assert (
                            bridge_id is not None
                        )  # only a bridged chat has a channel
                        room = await self._adopt_platform_chat(
                            tenant_id,
                            bridge_id,
                            exc.external_channel_id,
                            agents[0],
                            greeting,
                            operation_id,
                        )
                    except ValueError as exc:
                        raise ChatError(422, "CHAT_NOT_CREATED", str(exc)) from exc
                    except BridgeOperationError as exc:
                        # The platform refused the chat's channel and said why
                        # (a permission to turn on, a member missing from the
                        # server): pass that on, as room creation does.
                        raise ChatError(502, "CHAT_NOT_CREATED", str(exc)) from exc
                else:
                    room = found
                    opened_for = (room.metadata_ or {}).get("user_external_id")
                    if linked and opened_for is not None and opened_for != linked[1]:
                        raise ChatError(
                            409,
                            "LINKED_ACCOUNT_CHANGED",
                            "This chat was started with a different linked "
                            "account than the one now linked. Start a new chat.",
                        )
                    await self._room_service.reconcile_room(
                        room, [linked[1]] if linked else []
                    )
            for joiner in [user, *members]:
                client = await self.member_actor(tenant_id, joiner)
                await self._join(tenant_id, room, client)
                await self._make_lasting(tenant_id, joiner.id, room.id)
            async with tenant_session(self.session_factory, tenant_id) as session:
                await self._start_reading(
                    session, room.id, [joiner.id for joiner in [user, *members]]
                )
                finished = await session.execute(
                    update(ChatOperation)
                    .where(
                        ChatOperation.tenant_id == tenant_id,
                        ChatOperation.user_id == user.id,
                        ChatOperation.request_id == request_id,
                        ChatOperation.state != "done",
                    )
                    .values(state="done", room_id=room.id, result={"roomId": room.id})
                )
                await session.commit()
        self._memberships_changed(tenant_id, [user.id, *member_user_ids], [room.id])
        # The people the creator named, never the creator: once, by the
        # attempt whose update finished the chat. A retry on another replica
        # can get this far while the first is still provisioning, but only
        # one of them moves the operation to done.
        if members and cast("CursorResult[Any]", finished).rowcount == 1:
            emit_safely(
                self._telemetry, "room_users_added", {"user_count": len(members)}
            )
            # The people named were not there to see it made: the line is
            # what makes the room unread for them.
            await self._room_service.tell_created(
                room,
                user.name,
                [
                    *(member.name for member in members),
                    *(agent.display_name or agent.name for agent in agents),
                ],
            )
        if (
            announce_room_id is not None
            and cast("CursorResult[Any]", finished).rowcount == 1
        ):
            await self._announce_channel(
                tenant_id, agents[0].id, announce_room_id, room, operation_id
            )
        if len(agents) == 1:
            self._start_session(agents[0].id, room.id)
        return room

    async def _adopt_platform_chat(
        self,
        tenant_id: str,
        bridge_id: str,
        channel_id: str,
        agent: Agent,
        greeting: str | None,
        operation_id: str,
    ) -> Room:
        """The room the person's chat with the app already is, for a chat on a
        platform that keeps one per person (Teams), when that room is a direct
        room with this agent alone: the chat asked for, opened with the
        greeting as the agent's, once. Anything else is refused, saying what
        stands in the way."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            room = (
                await session.execute(
                    select(Room).where(
                        Room.bridge_id == bridge_id,
                        Room.external_channel_id == channel_id,
                    )
                )
            ).scalar_one_or_none()
            agent_ids = (
                await self._room_store.get_agent_ids(session, room.id)
                if room is not None
                else []
            )
            bridge = await session.get(CollaborationBridge, bridge_id)
        assert bridge is not None  # the chat was opened on it
        platform = messaging_platforms.lookup(bridge.type)
        label = platform.display_name if platform else bridge.display_name
        agent_label = agent.display_name or agent.name
        if room is None or room.channel_type != "direct":
            raise ChatError(
                409,
                "CHAT_IN_USE",
                f"Your chat with the Switch app in {label} is already used by "
                "another room in Switch, so it cannot be your chat with "
                f"{agent_label}.",
            )
        if room.archived_at is not None:
            raise ChatError(
                409,
                "CHAT_IN_USE",
                f"Your chat with the Switch app in {label} belongs to an archived "
                "room in Switch. Restore that room to continue there.",
            )
        if not agent_ids:
            raise ChatError(
                409,
                "CHAT_IN_USE",
                f"Your chat with the Switch app in {label} is already a room in "
                f"Switch, with no agent in it. Continue there: bring {agent_label} "
                f"in with !invite-agent @{agent.name}.",
            )
        if agent_ids != [agent.id]:
            raise ChatError(
                409,
                "CHAT_IN_USE",
                f"Your chat with the Switch app in {label} is already a room in "
                f"Switch with other agents, so it cannot be your chat with "
                f"{agent_label} alone. Continue there: bring it in with "
                f"!invite-agent @{agent.name} if it is not, and mention it.",
            )
        if greeting is not None:
            posted = await self._router.post_as_agent(
                tenant_id,
                agent.id,
                room.id,
                greeting,
                thread_root_id=None,
                client_txn_id=f"handoff-greeting:{operation_id}",
            )
            if posted is None:
                raise ChatError(
                    409,
                    "CHAT_IN_USE",
                    f"{agent_label} left your chat with the Switch app in {label} "
                    "while Switch was opening it. Continue there: bring it back "
                    f"with !invite-agent @{agent.name}.",
                )
        return room

    async def _require_announce_room(
        self,
        session: AsyncSession,
        tenant_id: str,
        user: User,
        room_id: str,
        agent_id: str,
    ) -> None:
        """The caller's own direct chat in Switch with the agent, or a refusal."""
        room, _ = await self.require_member(session, tenant_id, user, room_id)
        if (
            room.channel_type != "direct"
            or room.bridge_id is not None
            or await self._room_store.get_agent_ids(session, room.id) != [agent_id]
        ):
            raise ChatError(
                422,
                "ANNOUNCE_ROOM_NOT_DIRECT",
                "A new channel is announced only in your direct chat with its agent.",
            )

    async def _announce_channel(
        self,
        tenant_id: str,
        agent_id: str,
        announce_room_id: str,
        room: Room,
        operation_id: str,
    ) -> None:
        """The agent posts a link to the channel just made in `announce_room_id`.

        The channel is made by then, so a failure here is logged rather than
        failing the chat; keyed by the operation, so it is said once."""
        assert room.bridge_id is not None  # only a bridged chat is announced
        async with tenant_session(self.session_factory, tenant_id) as session:
            channel = await session.get(Room, room.id)
            bridge = await session.get(CollaborationBridge, room.bridge_id)
        assert channel is not None and bridge is not None
        platform = messaging_platforms.lookup(bridge.type)
        label = platform.display_name if platform else bridge.display_name
        name = (channel.metadata_ or {}).get(LINKED_CHANNEL_NAME_KEY)
        url = await channel_web_url(self._collab_lifecycle, channel)
        if url is None:
            logger.warning(
                "No web link to channel of room %s; announcing it without one",
                channel.id,
            )
        # A direct room on a platform is the person's chat with its app
        # (Teams), not a channel made for them.
        if channel.channel_type == "direct":
            body = (
                f"Switch opened a chat for us in {label}: [open it]({url}) — "
                "let’s continue there."
                if url is not None
                else f"Switch opened a chat for us in {label}: find it with the "
                f"Switch app in your {label} chats, and let’s continue there."
            )
        elif url is None:
            body = (
                f"Your private {label} channel is ready — find it in {label}, "
                f"and let’s continue there."
            )
        else:
            text = f"#{name}" if name else f"your private {label} channel"
            body = f"Your private {label} channel is ready: [{text}]({url}) — let’s continue there."
        try:
            posted = await self._router.post_as_agent(
                tenant_id,
                agent_id,
                announce_room_id,
                body,
                thread_root_id=None,
                client_txn_id=f"handoff-announce:{operation_id}",
            )
        except Exception:
            logger.exception(
                "Could not announce channel of room %s in room %s",
                channel.id,
                announce_room_id,
            )
            return
        if posted is None:
            logger.warning(
                "Agent %s is not in room %s; channel of room %s not announced there",
                agent_id,
                announce_room_id,
                channel.id,
            )

    @asynccontextmanager
    async def _provisioning_one_at_a_time(
        self, tenant_id: str, operation_id: str
    ) -> AsyncIterator[None]:
        """At most one attempt at an operation's room at once, across every
        server process: a session-level advisory lock, released with the
        connection if the process dies."""
        key = func.hashtext(f"chat-create:{operation_id}")
        async with tenant_session(self.session_factory, tenant_id) as session:
            await session.execute(select(func.pg_advisory_lock(key)))
            try:
                yield
            finally:
                await session.execute(select(func.pg_advisory_unlock(key)))

    @staticmethod
    async def _linked_account(
        session: AsyncSession, user_id: str, bridge_id: str
    ) -> tuple[str, str]:
        """The user's own account on the bridge as (username, external user
        id), from the identity they linked there; never one the client names."""
        bridge = await session.get(CollaborationBridge, bridge_id)
        if bridge is None or bridge.tenant_id != require_tenant_id():
            raise ChatError(404, "BRIDGE_NOT_FOUND", "No such bridge.")
        linked = [
            external
            for external in await ExternalUserStore().get_by_user(session, user_id)
            if external.bridge_id == bridge_id
        ]
        if not linked:
            raise ChatError(
                422,
                "ACCOUNT_NOT_LINKED",
                f"Your Switch account is not linked to an account on "
                f"{bridge.display_name}. Link it in your Switch settings, then "
                "try again.",
            )
        if len(linked) > 1:
            # Which one opens the DM must not depend on row order, here or on a retry.
            raise ChatError(
                409,
                "ACCOUNTS_AMBIGUOUS",
                f"Your Switch account is linked to {len(linked)} accounts on "
                f"{bridge.display_name}. Unlink the ones you no longer use in "
                "your Switch settings, then try again.",
            )
        return linked[0].external_username, linked[0].external_user_id

    async def _room_of_operation(
        self, session: AsyncSession, operation_id: str
    ) -> Room | None:
        return (
            await session.execute(
                select(Room).where(
                    Room.metadata_["chat_operation_id"].astext == operation_id
                )
            )
        ).scalar_one_or_none()

    async def stage_upload(
        self,
        tenant_id: str,
        user: User,
        room_id: str,
        *,
        upload_id: str,
        data: bytes,
        filename: str,
        mimetype: str,
    ) -> StagedUpload:
        """Store a file for a later send, keyed by the caller's upload id.

        A file no message uses within `staged_upload_ttl` is deleted by the
        data retention pass. One person may have at most
        `staged_upload_max_files` files, of `staged_upload_max_bytes` in all,
        staged and not yet sent in the workspace.
        """
        _require_client_id("uploadId", upload_id)
        mimetype = normalise_mime_type(mimetype) or "application/octet-stream"
        if not data:
            raise ChatError(422, "ATTACHMENT_REFUSED", f"'{filename}' is empty.")
        if len(data) > self._media_max_bytes:
            raise ChatError(
                422,
                "ATTACHMENT_REFUSED",
                f"'{filename}' is {len(data)} bytes, over the "
                f"{self._media_max_bytes}-byte limit.",
            )
        key = _upload_key(upload_id)
        payload_hash = _hash(
            {
                "roomId": room_id,
                "filename": filename,
                "mimetype": mimetype,
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
        async with tenant_session(self.session_factory, tenant_id) as session:
            room, _ = await self.require_member(session, tenant_id, user, room_id)
            if await self._claim(
                session,
                tenant_id=tenant_id,
                user_id=user.id,
                request_id=key,
                kind="upload",
                payload_hash=payload_hash,
                state="done",
                room_id=room.id,
            ):
                await self._require_room_to_stage(
                    session, tenant_id, user.id, key, filename, len(data)
                )
                uri = f"switch-media://{uuid.uuid4().hex}"
                await self._admit_media(session, user.id, [len(data)])
                await self._media_store.put(
                    session,
                    MediaBlob(
                        uri=uri,
                        content_type=mimetype,
                        filename=filename,
                        size=len(data),
                        data=data,
                    ),
                )
                staged = StagedUpload(upload_id, uri, filename, mimetype, len(data))
                await session.execute(
                    update(ChatOperation)
                    .where(
                        ChatOperation.tenant_id == tenant_id,
                        ChatOperation.user_id == user.id,
                        ChatOperation.request_id == key,
                    )
                    .values(result=_staged_result(staged))
                )
                await session.commit()
                return staged
            operation = await self._operation(session, user.id, key)
            assert operation is not None
            self._require_same(operation, "upload", payload_hash)
            return _staged(upload_id, operation)

    async def send(
        self,
        tenant_id: str,
        user: User,
        room_id: str,
        *,
        request_id: str,
        body: str,
        thread_root_id: str | None,
        upload_ids: list[str],
        mention_agent_id: str | None,
        mention_agent_ids: list[str],
        mention_user_ids: list[str],
        mention_spans: list[ChatMention],
        command: tuple[str, str] | None,
        card_press: CardPress | None,
    ) -> tuple[Room, list[Message]]:
        """Post the user's message, every part of it in one transaction.

        Files are staged first (`stage_upload`), so all that is left here is
        writing rows: each part, and the operation marked done, commit
        together or not at all. A retry after a failure before the commit
        posts it once; one after the commit answers the parts already posted.

        The agents the message is for are `mention_agent_ids` together with
        `mention_agent_id`, the one earlier clients send, as a set. The people
        it names, `mention_user_ids`, address no agent (`MENTIONS_KEY`).
        `mention_spans` say where in `body` each mention is written (UTF-16
        offsets, as the Console's strings count); an agent's span is for it as
        `mention_agent_ids` is, a person's addresses no agent.

        Switch Trust checks the text and each file first, as it does a
        message from any other platform, and a refusal of either raises
        ChatError TRUST_BLOCKED with nothing posted. Before that, a message
        longer than any may be raises MESSAGE_TOO_LONG, and one sent faster
        than one sender's allowance RATE_LIMITED (`send_limits.py`). The
        length is of `body` as typed: the notes and mentions Switch adds to it
        below do not count against the person. A retry of a send already
        posted is neither charged nor checked again (`_admitted_and_checked`).

        With `card_press` the message is that press (`press_card`), and the
        card's answer is recorded in the same transaction, so a card is
        answered exactly when its press is posted; a card already answered
        raises ChatError CARD_ANSWERED with nothing posted.
        """
        _require_client_id("requestId", request_id)
        for upload_id in upload_ids:
            _require_client_id("uploadId", upload_id)
        mentions = sorted(set(mention_agent_ids))
        people = sorted(set(mention_user_ids))
        typed = _span_texts(body, mention_spans)
        request: dict[str, object] = {
            "roomId": room_id,
            "body": body,
            "threadRootId": thread_root_id,
            "uploadIds": upload_ids,
            "mentionAgentId": mention_agent_id,
        }
        if mentions:
            request["mentionAgentIds"] = mentions
        if people:
            request["mentionUserIds"] = people
        if mention_spans:
            request["mentionSpans"] = [span.model_dump() for span in mention_spans]
        if card_press is not None:
            request["cardPress"] = {
                "cardId": card_press.card.transport_event_id,
                "buttonId": card_press.button.id,
            }
        payload_hash = _hash(request)
        if mention_agent_id is not None:
            mentions = sorted({*mentions, mention_agent_id})
        mentions = sorted(
            {*mentions, *(span.id for span in mention_spans if span.kind == "agent")}
        )
        people = sorted(
            {*people, *(span.id for span in mention_spans if span.kind == "user")}
        )
        as_written = body
        body = await self._admitted_and_checked(
            tenant_id,
            user,
            room_id,
            request_id=request_id,
            body=body,
            upload_ids=upload_ids,
            command=None if command is None else command[0],
        )
        # Switch Trust changed or flagged the text: its raw copy in the
        # press's structured form must not ride along.
        checked_as_written = body == as_written
        async with tenant_session(self.session_factory, tenant_id) as session:
            room, client = await self.require_member(session, tenant_id, user, room_id)
            operation = await self._operation(session, user.id, request_id)
            if operation is not None:
                self._require_same(operation, "send", payload_hash)
                return room, await self._posted(session, room, operation)

            if room.frozen_at is not None:
                raise ChatError(409, "ROOM_FROZEN", refusal_text(room.name, "frozen"))
            unarchive = room.archived_at is not None
            if unarchive and not self.can_manage(user, room):
                raise ChatError(
                    403,
                    "NOT_A_MANAGER",
                    "This chat is archived. Only its owner can bring it back by "
                    "writing in it.",
                )
            if not body.strip() and not upload_ids:
                raise ChatError(422, "EMPTY_MESSAGE", "There is nothing to send.")
            uploads = [
                await self._staged_upload(session, user.id, room.id, upload_id)
                for upload_id in upload_ids
            ]
            try:
                self._router.media_limits.check_post([u.size for u in uploads])
            except MediaPostTooLarge as error:
                raise ChatError(422, "ATTACHMENT_REFUSED", str(error)) from error
            root = await self._thread_root(session, room, thread_root_id)
            # `!set-alias @helper @h`, typed here as on any platform, is a room
            # command: written as the command event a bridge writes for it, so
            # the room's command handling runs it, rather than as a message the
            # agents read. Its mentions are its arguments, written as typed.
            if command is not None:
                mentions, people, mention_spans, typed = [], [], [], []
            shift = 0
            if mentions:
                written = body
                body = await self._with_mentions(session, room, mentions, body)
                if body != written:
                    shift = _utf16_len(body) - _utf16_len(written)
            named_people = await self._named_people(
                session,
                room,
                people,
                mentions,
                [
                    text[1:]
                    for text, span in zip(typed, mention_spans, strict=True)
                    if span.kind == "user"
                ],
                [
                    {**span.model_dump(), "offset": span.offset + shift}
                    for span in mention_spans
                ],
            )

            if not await self._claim(
                session,
                tenant_id=tenant_id,
                user_id=user.id,
                request_id=request_id,
                kind="send",
                payload_hash=payload_hash,
                state="done",
                room_id=room.id,
            ):
                operation = await self._operation(session, user.id, request_id)
                assert operation is not None
                self._require_same(operation, "send", payload_hash)
                return room, await self._posted(session, room, operation)

            contents = _parts(
                body,
                uploads,
                sender_name=user.name,
                thread_root_id=root,
                group_id=str(
                    uuid.uuid5(
                        _CHATS_NAMESPACE,
                        f"{tenant_id}:{client.id}:{room.id}:{request_id}",
                    )
                ),
            )
            if named_people is not None:
                contents[0][MENTIONS_KEY] = named_people
            if card_press is not None:
                await self._answer_card(session, tenant_id, user, card_press)
                if checked_as_written:
                    contents[0][UI_PRESS_KEY] = {
                        "action": card_press.button.id,
                        "value": card_press.button.value,
                        "label": card_press.button.label,
                        "card_event_id": card_press.card.transport_event_id,
                    }
            if unarchive:
                try:
                    await self._room_service.require_unarchive(session, user.id, 1)
                except QuotaExceeded as exc:
                    raise ChatError(422, "CHAT_NOT_UNARCHIVED", str(exc)) from exc
                # Before the rows: an archived room takes no posts
                # (`room_read_only.py`), and writing in it is what brings it back.
                await self._room_store.set_archived(session, room.id, False)
                await record_audit_event(
                    session,
                    tenant_id=tenant_id,
                    actor_user_id=user.id,
                    action=AuditAction.ROOM_UNARCHIVED,
                    target_type="room",
                    target_id=room.id,
                    details={"name": room.name, "via": "message"},
                )
            posted: list[Message] = []
            routed: list[Routed] = []
            if command is not None:
                name, args = command
                contents = [
                    {
                        "command": name,
                        "args": args,
                        "user_id": client.transport_user_id,
                        "user_name": user.name,
                        **(
                            {"m.relates_to": contents[0]["m.relates_to"]}
                            if "m.relates_to" in contents[0]
                            else {}
                        ),
                    }
                ]
            for index, content in enumerate(contents):
                message = message_row(
                    room_id=room.id,
                    event_id=new_event_id(),
                    sender_id=client.transport_user_id,
                    sender_client_id=client.id,
                    sender_name=user.name,
                    event_type=MESSAGE_EVENT_TYPE
                    if command is None
                    else COMMAND_EVENT_TYPE,
                    content=content,
                    client_txn_id=f"{request_id}:{index}",
                )
                try:
                    stored = await self._router.store(
                        session,
                        tenant_id=tenant_id,
                        room_id=room.id,
                        transport_room_id=room.transport_room_id,
                        message=message,
                        attachments=attachments_in(content),
                    )
                except MessageTooLong as error:
                    # Within the limit as typed (`_admitted_and_checked`),
                    # and past even the room a row keeps for the notes and
                    # mentions Switch wrote into it (`SWITCH_ADDITIONS_MAX_CHARS`).
                    raise ChatError(422, "MESSAGE_TOO_LONG", str(error)) from error
                except ReachRefused as error:
                    raise ChatError(422, error.reason.upper(), str(error)) from error
                routed.append(stored)
                posted.append(message)
            # A command is not something said, so it is neither metered nor
            # reported as a message, as one typed on a platform is not.
            if command is None:
                await self._usage_store.record(
                    session,
                    tenant_id=tenant_id,
                    metric=UsageMetric.MESSAGES,
                    client_id=client.id,
                    model="",
                    amount=len(posted),
                )
            await session.execute(
                update(ChatOperation)
                .where(
                    ChatOperation.tenant_id == tenant_id,
                    ChatOperation.user_id == user.id,
                    ChatOperation.request_id == request_id,
                )
                .values(result={"messageIds": [m.transport_event_id for m in posted]})
            )
            await session.commit()
        if unarchive:
            self._room_service.room_changed(tenant_id, room.id)
        for each in routed:
            each.committed()
        if command is None:
            self._observe(tenant_id, room.id, client.id, uploads, root)
        for content in contents:
            metrics().increment(
                MESSAGES_SENT,
                {"kind": _sent_kind(command, content), "actor": "human"},
            )
        return room, posted

    async def press_card(
        self,
        tenant_id: str,
        user: User,
        room_id: str,
        *,
        request_id: str,
        card_id: str,
        button_id: str,
    ) -> tuple[Room, list[Message]]:
        """Someone in the room pressed a Button on an agent's card.

        As a press on a messaging app does, it goes to the room as the
        presser's message to the card's author, in the card's thread:
        `@<agent> Clicked “<label>” (action: <id>, value: <value>)`, with
        what the button says made inert, and the press structured under
        `UI_PRESS_KEY` unless Switch Trust changed or flagged the text. The
        card and the button come from the card's message, never the caller.
        It is a send (`send`), so it gets the same membership, pace and Switch
        Trust checks, once the presser is shown to be someone who may address
        the author. A card takes one answer: a press on one already answered,
        here or on a messaging app the room is bridged to, raises ChatError
        CARD_ANSWERED; a retry of the press that answered it answers again
        with what it posted.
        """
        async with tenant_session(self.session_factory, tenant_id) as session:
            room, client = await self.require_member(session, tenant_id, user, room_id)
            found = await self._message_store.list_by_transport_event_ids(
                session, room.id, [card_id]
            )
            card = found[0] if found else None
            author = (
                await self._agent_store.get_by_client_id(session, card.sender_client_id)
                if card is not None and card.sender_client_id is not None
                else None
            )
            if (
                card is None
                or author is None
                or card.event_type != MESSAGE_EVENT_TYPE
                or UI_CONTENT_KEY not in (card.content or {})
            ):
                raise ChatError(
                    404, "CARD_NOT_FOUND", "That message is not an agent's card here."
                )
            try:
                spec = parse_ui_spec(card.content[UI_CONTENT_KEY])
            except UISpecError as error:
                logger.warning(
                    "Refused a press on card %s in room %s: its spec no longer "
                    "parses: %s",
                    card.transport_event_id,
                    room.id,
                    error,
                )
                raise ChatError(
                    422, "CARD_NOT_FOUND", "That card can no longer be answered."
                ) from error
            button = next((b for b in card_buttons(spec) if b.id == button_id), None)
            if button is None:
                raise ChatError(
                    422, "BUTTON_NOT_ON_CARD", "That button is not on this card."
                )
            decision = await self._addressing.permitted(
                session, agent=author, room_id=room.id, sender=client.transport_user_id
            )
            if not decision.allowed:
                raise ChatError(403, "AGENT_NOT_ALLOWED", decision.refusal)
        details = f"action: {button.id}" + (
            f", value: {button.value}" if button.value else ""
        )
        return await self.send(
            tenant_id,
            user,
            room_id,
            request_id=request_id,
            body=(
                f"Clicked “{defuse_label_markup(button.label)}” "
                f"({defuse_label_markup(details)})"
            ),
            thread_root_id=card.transport_event_id,
            upload_ids=[],
            mention_agent_id=None,
            mention_agent_ids=[author.id],
            mention_user_ids=[],
            mention_spans=[],
            command=None,
            card_press=CardPress(card=card, button=button),
        )

    async def _answer_card(
        self, session: AsyncSession, tenant_id: str, user: User, press: CardPress
    ) -> None:
        """Record `press` as its card's answer, in the caller's transaction.
        Raises ChatError CARD_ANSWERED when the card has one, from here or
        from a messaging app. One conditional insert, so of two presses at
        once only one is recorded."""
        answered = await card_answers(session, [press.card])
        if press.card.id in answered:
            raise _card_answered(answered[press.card.id])
        inserted = await session.execute(
            pg_insert(CardAnswer)
            .values(
                tenant_id=tenant_id,
                card_message_id=press.card.id,
                answered_by_user_id=user.id,
                action=press.button.id,
                label=press.button.label,
            )
            .on_conflict_do_nothing(index_elements=[CardAnswer.card_message_id])
            .returning(CardAnswer.card_message_id)
        )
        if inserted.scalar_one_or_none() is None:
            answered = await card_answers(session, [press.card])
            raise _card_answered(answered[press.card.id])

    async def toggle_reaction(
        self,
        tenant_id: str,
        user: User,
        room_id: str,
        message_id: str,
        *,
        emoji: str,
    ) -> tuple[str, str, bool, list[Any]]:
        """Toggle an emoji reaction on a message in a chat room for ``user``.

        Adds or removes the user's ``m.reaction`` row, mirrors the change to the
        connected collaboration bridge when bridged, and evaluates workflow
        reaction triggers / handoffs when a reaction is added.
        """
        from sqlalchemy import delete, or_

        from switch_core.bridges.collaboration.reactions import to_unicode_emoji
        from switch_core.chats.views import reactions_for_events
        from switch_core.db.models import BridgeMessageMap, RoomLink

        display_emoji = to_unicode_emoji(emoji)
        if (
            not display_emoji
            or len(display_emoji) > 64
            or any(ord(ch) < 32 for ch in display_emoji)
        ):
            raise ChatError(
                422,
                "INVALID_EMOJI",
                "Emoji must be a non-empty string up to 64 characters with no control characters.",
            )
        target_ref = message_id.strip()
        if not target_ref:
            raise ChatError(422, "INVALID_MESSAGE_ID", "Message ID must not be empty.")

        routed_list: list[Routed] = []
        bridge_id: str | None = None
        external_channel_id: str | None = None
        external_post_id: str | None = None

        async with tenant_session(self.session_factory, tenant_id) as session:
            room, client = await self.require_member(session, tenant_id, user, room_id)
            ro = read_only_state(room)
            if ro is not None:
                raise ChatError(403, "ROOM_READ_ONLY", refusal_text(room.name, ro))

            target_msg = (
                await session.execute(
                    select(Message).where(
                        Message.tenant_id == tenant_id,
                        Message.room_id == room.id,
                        or_(
                            Message.transport_event_id == target_ref,
                            Message.id == target_ref,
                        ),
                    )
                )
            ).scalar_one_or_none()
            if target_msg is None:
                raise ChatError(
                    404, "MESSAGE_NOT_FOUND", "That message was not found in this chat."
                )
            target_event_id = target_msg.transport_event_id
            target_thread_root = (
                target_msg.thread_root_event_id or target_msg.transport_event_id
            )
            source_preview = (target_msg.body or "").strip()[:500]

            # Serialize concurrent toggles for the same (room, message, sender, emoji)
            # so double-clicks never insert duplicate `m.reaction` rows or double-fire triggers.
            await session.execute(
                select(
                    func.pg_advisory_xact_lock(
                        func.hashtext(f"rx:{tenant_id}:{room.id}:{target_event_id}"),
                        func.hashtext(f"{client.id}:{display_emoji}"),
                    )
                )
            )

            existing_rows = (
                (
                    await session.execute(
                        select(Message).where(
                            Message.tenant_id == tenant_id,
                            Message.room_id == room.id,
                            Message.event_type == "m.reaction",
                            Message.sender_client_id == client.id,
                            Message.content["m.relates_to"]["event_id"].astext
                            == target_event_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            matching_ids: list[str] = []
            for row in existing_rows:
                rel = (
                    row.content.get("m.relates_to")
                    if isinstance(row.content, dict)
                    else None
                )
                if (
                    isinstance(rel, dict)
                    and rel.get("rel_type") == "m.annotation"
                    and rel.get("event_id") == target_event_id
                    and rel.get("key") == display_emoji
                ):
                    matching_ids.append(row.id)

            if room.bridge_id and room.external_channel_id:
                bridge_id = room.bridge_id
                external_channel_id = room.external_channel_id
                mapping = (
                    await session.execute(
                        select(BridgeMessageMap).where(
                            BridgeMessageMap.tenant_id == tenant_id,
                            BridgeMessageMap.bridge_id == room.bridge_id,
                            BridgeMessageMap.transport_event_id == target_event_id,
                        )
                    )
                ).scalar_one_or_none()
                if mapping is not None:
                    external_post_id = mapping.external_post_id

            if matching_ids:
                await session.execute(
                    delete(Message).where(
                        Message.tenant_id == tenant_id,
                        Message.id.in_(matching_ids),
                    )
                )
                # Emit a lightweight reaction-removed marker so live SSE streams
                # re-emit the target message and clear the removed pill immediately.
                rm_msg = message_row(
                    room_id=room.id,
                    event_id=new_event_id(),
                    sender_id=client.transport_user_id,
                    sender_client_id=client.id,
                    sender_name=user.name,
                    event_type="m.reaction.removed",
                    content={
                        "m.relates_to": {
                            "rel_type": "m.annotation",
                            "event_id": target_event_id,
                            "key": display_emoji,
                        }
                    },
                    client_txn_id=None,
                )
                routed_list.append(
                    await self._router.store(
                        session,
                        tenant_id=tenant_id,
                        room_id=room.id,
                        transport_room_id=room.transport_room_id,
                        message=rm_msg,
                        attachments=[],
                    )
                )
                added = False
            else:
                rx_msg = message_row(
                    room_id=room.id,
                    event_id=new_event_id(),
                    sender_id=client.transport_user_id,
                    sender_client_id=client.id,
                    sender_name=user.name,
                    event_type="m.reaction",
                    content={
                        "m.relates_to": {
                            "rel_type": "m.annotation",
                            "event_id": target_event_id,
                            "key": display_emoji,
                        }
                    },
                    client_txn_id=None,
                )
                routed = await self._router.store(
                    session,
                    tenant_id=tenant_id,
                    room_id=room.id,
                    transport_room_id=room.transport_room_id,
                    message=rx_msg,
                    attachments=[],
                )
                routed_list.append(routed)
                added = True

                # Evaluate workflow reaction triggers & deterministic handoffs
                # when a human reacts in Switch Chats or a Workflow Sandbox Room.
                meta = room.metadata_ if isinstance(room.metadata_, dict) else {}
                raw_triggers = meta.get("workflow_triggers")
                raw_handoffs = meta.get("workflow_handoffs")
                if raw_triggers or raw_handoffs:
                    from switch_core.delivery.room_triggers import (
                        WORKFLOW_HANDOFF_KEY,
                        HandoffTriggerConfig,
                        RoomTriggerConfig,
                        evaluate_reaction_triggers,
                    )

                    triggers: list[RoomTriggerConfig] = []
                    if isinstance(raw_triggers, list):
                        for entry in raw_triggers:
                            if (
                                isinstance(entry, dict)
                                and entry.get("kind") == "reaction"
                                and isinstance(entry.get("emojis"), list)
                                and entry["emojis"]
                            ):
                                triggers.append(
                                    RoomTriggerConfig(
                                        kind="reaction",
                                        emojis=tuple(str(e) for e in entry["emojis"]),
                                    )
                                )
                    room_key = str(meta.get("workflow_room_key") or room.name)
                    handoffs: list[HandoffTriggerConfig] = []
                    if isinstance(raw_handoffs, list):
                        for entry in raw_handoffs:
                            if not isinstance(entry, dict):
                                continue
                            to_room = entry.get("to_room")
                            rx_list = entry.get("deterministic_reactions")
                            if (
                                isinstance(to_room, str)
                                and to_room
                                and isinstance(rx_list, list)
                                and rx_list
                            ):
                                handoffs.append(
                                    HandoffTriggerConfig(
                                        from_room=room_key,
                                        to_room=to_room,
                                        label=str(entry.get("label") or to_room),
                                        deterministic_reactions=tuple(
                                            str(e) for e in rx_list
                                        ),
                                    )
                                )
                    if triggers or handoffs:
                        from switch_core.delivery.room_triggers import (
                            TriggerDeduplicator,
                        )

                        deduper = getattr(self, "_reaction_deduper", None)
                        if deduper is None:
                            deduper = TriggerDeduplicator(window_seconds=300.0)
                            self._reaction_deduper = deduper
                        matched_triggers, matched_handoffs = evaluate_reaction_triggers(
                            room_id=room.id,
                            message_ref=target_event_id,
                            raw_reaction=display_emoji,
                            added=True,
                            triggers=triggers,
                            handoffs=handoffs,
                            sender_kind="human",
                            deduplicator=deduper,
                        )
                        if matched_triggers:
                            agent_rows = (
                                await session.execute(
                                    select(Agent.name, room_agents.c.alias)
                                    .join(
                                        room_agents, room_agents.c.agent_id == Agent.id
                                    )
                                    .where(
                                        room_agents.c.tenant_id == tenant_id,
                                        room_agents.c.room_id == room.id,
                                    )
                                )
                            ).all()
                            mentions = " ".join(
                                f"@{alias or name}" for name, alias in agent_rows
                            )
                            wake_body = (
                                f"{mentions} Reaction {display_emoji} added by {user.name}."
                                if mentions
                                else f"Reaction {display_emoji} added by {user.name}."
                            )
                            wake_content = message_content(
                                wake_body,
                                sender_name=user.name,
                                thread_root_id=target_thread_root,
                            )
                            wake_content["com.switch.workflow_reaction_trigger"] = True
                            wake_content["workflow_reaction"] = (
                                matched_triggers[0].reaction or display_emoji
                            )
                            wake_content["workflow_reaction_target_event_id"] = (
                                target_event_id
                            )
                            wake_msg = message_row(
                                room_id=room.id,
                                event_id=new_event_id(),
                                sender_id=client.transport_user_id,
                                sender_client_id=client.id,
                                sender_name=user.name,
                                event_type=MESSAGE_EVENT_TYPE,
                                content=wake_content,
                                client_txn_id=None,
                            )
                            routed_list.append(
                                await self._router.store(
                                    session,
                                    tenant_id=tenant_id,
                                    room_id=room.id,
                                    transport_room_id=room.transport_room_id,
                                    message=wake_msg,
                                    attachments=[],
                                )
                            )
                        for h in matched_handoffs:
                            links = (
                                await session.execute(
                                    select(RoomLink, Room)
                                    .join(Room, Room.id == RoomLink.target_room_id)
                                    .where(
                                        RoomLink.tenant_id == tenant_id,
                                        RoomLink.source_room_id == room.id,
                                        Room.archived_at.is_(None),
                                    )
                                )
                            ).all()
                            target_room_row: Room | None = None
                            for _link, candidate in links:
                                cmeta = (
                                    candidate.metadata_
                                    if isinstance(candidate.metadata_, dict)
                                    else {}
                                )
                                if (
                                    cmeta.get("workflow_room_key") == h.to_room
                                    or candidate.name == h.to_room
                                ):
                                    target_room_row = candidate
                                    break
                            if target_room_row is None:
                                continue
                            if (
                                bool(target_room_row.is_sandbox)
                                != bool(room.is_sandbox)
                                or read_only_state(target_room_row) is not None
                            ):
                                continue
                            correlation_id = f"rx:{target_event_id}:{h.reaction}"
                            existing_handoff = (
                                await session.execute(
                                    select(Message.id)
                                    .where(
                                        Message.tenant_id == tenant_id,
                                        Message.room_id == target_room_row.id,
                                        Message.content[
                                            "handoff_correlation_id"
                                        ].astext
                                        == correlation_id,
                                    )
                                    .limit(1)
                                )
                            ).scalar_one_or_none()
                            if existing_handoff is not None:
                                continue
                            target_agents = (
                                await session.execute(
                                    select(Agent.name, room_agents.c.alias)
                                    .join(
                                        room_agents, room_agents.c.agent_id == Agent.id
                                    )
                                    .where(
                                        room_agents.c.tenant_id == tenant_id,
                                        room_agents.c.room_id == target_room_row.id,
                                    )
                                )
                            ).all()
                            t_mentions = " ".join(
                                f"@{alias or name}" for name, alias in target_agents
                            )
                            header = (
                                f"{t_mentions} [Handoff · {h.label}]"
                                if t_mentions
                                else f"[Handoff · {h.label}]"
                            )
                            handoff_body = (
                                f"{header} Triggered by {display_emoji} from #{room.name}.\n\n{source_preview}"
                                if source_preview
                                else f"{header} Triggered by {display_emoji} from #{room.name}."
                            )
                            handoff_content = message_content(
                                handoff_body, sender_name=user.name
                            )
                            handoff_content[WORKFLOW_HANDOFF_KEY] = True
                            handoff_content["handoff_correlation_id"] = correlation_id
                            handoff_content["handoff_source_room_id"] = room.id
                            handoff_content["handoff_target_room_id"] = (
                                target_room_row.id
                            )
                            handoff_content["handoff_hop_depth"] = 1
                            # If target room is private and this user is not a member,
                            # attribute the escalation to the platform admin client
                            # carrying `on_behalf_of` (matching bridge handoffs) rather
                            # than writing directly under a non-member user's client.
                            from switch_core.clients.admin_messages import (
                                PLATFORM_MARKER,
                            )
                            from switch_core.db.models import ClientRoom

                            is_target_member = (
                                await session.get(
                                    ClientRoom,
                                    {
                                        "client_id": client.id,
                                        "room_id": target_room_row.id,
                                    },
                                )
                                is not None
                            )
                            sender_transport_id = client.transport_user_id
                            sender_client_id = client.id
                            sender_label = user.name
                            if (
                                target_room_row.read_visibility == "private"
                                and not is_target_member
                            ):
                                admin_client = (
                                    await session.execute(
                                        select(Client)
                                        .where(
                                            Client.tenant_id == tenant_id,
                                            Client.type == "admin",
                                        )
                                        .limit(1)
                                    )
                                ).scalar_one_or_none()
                                if admin_client is not None:
                                    sender_transport_id = (
                                        admin_client.transport_user_id
                                    )
                                    sender_client_id = admin_client.id
                                    sender_label = admin_client.display_name
                                    handoff_content[PLATFORM_MARKER] = {
                                        "on_behalf_of": {
                                            "user_id": user.id,
                                            "name": user.name,
                                        }
                                    }
                            handoff_msg = message_row(
                                room_id=target_room_row.id,
                                event_id=new_event_id(),
                                sender_id=sender_transport_id,
                                sender_client_id=sender_client_id,
                                sender_name=sender_label,
                                event_type=MESSAGE_EVENT_TYPE,
                                content=handoff_content,
                                client_txn_id=None,
                            )
                            routed_list.append(
                                await self._router.store(
                                    session,
                                    tenant_id=tenant_id,
                                    room_id=target_room_row.id,
                                    transport_room_id=target_room_row.transport_room_id,
                                    message=handoff_msg,
                                    attachments=[],
                                )
                            )

            await session.commit()
            for r in routed_list:
                r.committed()

            reactions_map = await reactions_for_events(
                session, room.id, {target_event_id}
            )
            reactions = reactions_map.get(target_event_id, [])

        if bridge_id and external_channel_id and external_post_id:
            adapter = self._collab_lifecycle.get_adapter(bridge_id)
            if adapter is not None:
                try:
                    if added:
                        await adapter.add_emoji_reaction(
                            external_channel_id, external_post_id, display_emoji
                        )
                    elif not any(rx.emoji == display_emoji for rx in reactions):
                        await adapter.remove_emoji_reaction(
                            external_channel_id, external_post_id, display_emoji
                        )
                except Exception:
                    logger.warning(
                        "Failed to sync reaction %s on bridge %s",
                        display_emoji,
                        bridge_id,
                        exc_info=True,
                    )

        return target_event_id, display_emoji, added, reactions

    def _observe(
        self,
        tenant_id: str,
        room_id: str,
        client_id: str,
        uploads: list[StagedUpload],
        thread_root: str | None,
    ) -> None:
        """Tell the observer a person said something, once per post however
        many files it carried. After the commit, so guarded."""
        observe_safely(
            self._message_observer,
            ParticipantMessage(
                tenant_id=tenant_id,
                room_id=room_id,
                sender_client_id=client_id,
                sender_role=MEMBER_CLIENT_TYPE,
                sender_is_app=False,
                has_attachment=bool(uploads),
                in_thread=thread_root is not None,
            ),
        )

    async def control(
        self,
        tenant_id: str,
        user: User,
        room_id: str,
        *,
        request_id: str,
        agent_id: str,
        command: RoomControl,
        message_id: str | None,
    ) -> str:
        """Post `!<command> @agent` as the user; the command's event id.

        `retry` names the room message whose turn to run again (`message_id`):
        one the agent took a turn for, sent by the caller or in a room the
        caller manages. It is posted as `!retry @agent <message id>`.

        Written as the `com.switch.command` event a platform bridge writes for
        a typed `!interrupt`, so the agents' own command handling, addressing
        gate and in-room acknowledgement apply unchanged. The addressing check
        here only turns a refusal into an answer instead of a room message.
        Drawn from the user's message allowance as the same command typed is
        (`_admit`): a retry, reset or compact sets the agent to work, and only
        an interrupt draws nothing, so the agent can always be stopped. A
        retry of a request already made is not charged again.
        """
        _require_client_id("requestId", request_id)
        if (command == "retry") != (message_id is not None):
            raise ChatError(
                422,
                "INVALID_CONTROL",
                "A retry names the message to run again, and only a retry does.",
            )
        payload_hash = _hash(
            {
                "roomId": room_id,
                "agentId": agent_id,
                "command": command,
                **({"messageId": message_id} if message_id is not None else {}),
            }
        )
        async with tenant_session(self.session_factory, tenant_id) as session:
            room, client = await self.require_member(session, tenant_id, user, room_id)
            operation = await self._operation(session, user.id, request_id)
            if operation is not None:
                self._require_same(operation, "control", payload_hash)
                return str((operation.result or {})["commandId"])

            state = read_only_state(room)
            if state is not None:
                raise ChatError(
                    409, f"ROOM_{state.upper()}", refusal_text(room.name, state)
                )
            if agent_id not in await self._room_store.get_agent_ids(session, room.id):
                raise ChatError(
                    422, "AGENT_NOT_IN_CHAT", "That agent is not in this chat."
                )
            agent = await self._agent_store.get(session, agent_id)
            assert agent is not None
            decision = await self._addressing.permitted(
                session, agent=agent, room_id=room.id, sender=client.transport_user_id
            )
            if not decision.allowed:
                raise ChatError(403, "AGENT_NOT_ALLOWED", decision.refusal)
            if command == "retry":
                assert message_id is not None
                await self._require_retryable(
                    session, tenant_id, user, room, client, agent, message_id
                )
            # `!interrupt` stops the agent's running turn wherever it runs; this check can race a turn change.
            if command == "interrupt":
                turn = await self._activity_store.newest_running_turn(session, agent.id)
                if turn is None or turn.room_id != room.id:
                    raise ChatError(
                        409,
                        "NOTHING_RUNNING_HERE",
                        f"{agent.name}'s current turn is not in this chat.",
                    )
            args = f"@{agent.name}" + (
                f" {message_id}" if message_id is not None else ""
            )
            self._admit_into_room(tenant_id, room, user.id, args, command)

            if not await self._claim(
                session,
                tenant_id=tenant_id,
                user_id=user.id,
                request_id=request_id,
                kind="control",
                payload_hash=payload_hash,
                state="done",
                room_id=room.id,
            ):
                operation = await self._operation(session, user.id, request_id)
                assert operation is not None
                self._require_same(operation, "control", payload_hash)
                return str((operation.result or {})["commandId"])

            command_id = new_event_id()
            routed = await self._router.store(
                session,
                tenant_id=tenant_id,
                room_id=room.id,
                transport_room_id=room.transport_room_id,
                message=message_row(
                    room_id=room.id,
                    event_id=command_id,
                    sender_id=client.transport_user_id,
                    sender_client_id=client.id,
                    sender_name=user.name,
                    event_type=COMMAND_EVENT_TYPE,
                    content={
                        "command": command,
                        "args": args,
                        "user_id": client.transport_user_id,
                        "user_name": user.name,
                    },
                    client_txn_id=request_id,
                ),
                attachments=[],
            )
            await session.execute(
                update(ChatOperation)
                .where(
                    ChatOperation.tenant_id == tenant_id,
                    ChatOperation.user_id == user.id,
                    ChatOperation.request_id == request_id,
                )
                .values(result={"commandId": command_id})
            )
            await session.commit()
        routed.committed()
        return command_id

    async def _require_retryable(
        self,
        session: AsyncSession,
        tenant_id: str,
        user: User,
        room: Room,
        client: Client,
        agent: Agent,
        message_id: str,
    ) -> None:
        """Refuse a retry of anything but a message of this room the agent took a
        turn for, asked by whoever sent it or someone who manages the room."""
        message = (
            await session.execute(
                select(Message).where(
                    Message.room_id == room.id,
                    Message.transport_event_id == message_id,
                )
            )
        ).scalar_one_or_none()
        if message is None:
            raise ChatError(
                404, "MESSAGE_NOT_FOUND", "That message is not in this chat."
            )
        if message.sender_client_id != client.id and not self.can_manage(user, room):
            raise ChatError(
                403,
                "NOT_YOUR_MESSAGE",
                "Only whoever sent that message, or someone who manages the chat, can retry it.",
            )
        turn = await self._activity_store.turn_for_message(
            session, agent.id, room.id, message_id
        )
        if turn is None:
            raise ChatError(
                409,
                "NOTHING_TO_RETRY",
                f"{agent.name} took no turn for that message, so there is nothing to retry.",
            )
        if turn.status not in RETRYABLE_TURN_STATUSES:
            raise ChatError(
                409,
                "NOTHING_TO_RETRY",
                f"{agent.name}'s turn for that message did not fail and was not "
                "interrupted, so there is nothing to retry.",
            )

    async def warm(
        self, tenant_id: str, user: User, room_id: str, *, agent_id: str
    ) -> None:
        """Ask the controller of the user's own agent to start its session for
        this chat before the first message. A hint: nothing waits for it, and
        an agent no controller hosts is not warmed. The controller is asked
        through whichever process holds its socket
        (`AgentConnectionRegistry.relay_warm`)."""
        async with tenant_session(self.session_factory, tenant_id) as session:
            room, client = await self.require_member(session, tenant_id, user, room_id)
            if agent_id not in await self._room_store.get_agent_ids(session, room.id):
                raise ChatError(
                    422, "AGENT_NOT_IN_CHAT", "That agent is not in this chat."
                )
            agent = await self._agent_store.get(session, agent_id)
            assert agent is not None
            decision = await self._addressing.permitted(
                session, agent=agent, room_id=room.id, sender=client.transport_user_id
            )
            if not decision.allowed:
                raise ChatError(403, "AGENT_NOT_ALLOWED", decision.refusal)
        self._start_session(agent_id, room.id)

    def _start_session(self, agent_id: str, room_id: str) -> None:
        """A hint to a controller-hosted agent: nothing waits for it. An agent
        no controller hosts is started by the Console that runs it."""
        if not self._connections.controllers.is_bound(agent_id):
            return
        if not self._connections.relay_warm(agent_id, room_id):
            logger.warning(
                "Could not start agent %s's session for room %s: its controller is not connected or it is stopped",
                agent_id,
                room_id,
            )

    async def _posted(
        self, session: AsyncSession, room: Room, operation: ChatOperation
    ) -> list[Message]:
        ids = (operation.result or {}).get("messageIds", [])
        rows = await self._message_store.list_by_transport_event_ids(
            session, room.id, ids
        )
        return sorted(rows, key=lambda m: m.seq)

    def _admit_into_room(
        self,
        tenant_id: str,
        room: Room,
        user_id: str,
        body: str,
        command: str | None,
    ) -> None:
        """Admit a message, or the room command `command`: the sender's own
        limits (`_admit_message`) together with the room's and the
        workspace's ceilings (`send_ceilings.py`), all asked before any is
        drawn on, each refusal as a ChatError."""
        ceilings = self._router.send_ceilings
        if ceilings is None:
            self._admit_message(user_id, body, command)
            return
        try:
            ceilings.admit(
                tenant_id,
                room.transport_room_id,
                user_id,
                command=command,
                actor="human",
                own=lambda: self._admit_message(user_id, body, command),
            )
        except SendRateLimited as error:
            raise ChatError(429, "RATE_LIMITED", str(error)) from error

    async def _admitted_and_checked(
        self,
        tenant_id: str,
        user: User,
        room_id: str,
        *,
        request_id: str,
        body: str,
        upload_ids: list[str],
        command: str | None,
    ) -> str:
        """The body to post once the sender's allowance has let it in
        (`_admit`) and Switch Trust has checked it and the files
        (`trust/attachments.py`): redacted if it redacted the text, with a
        note for anything flagged or not checked. A retry of a send already
        posted is neither: `send` answers it with what was posted the first
        time, so it is never refused for a pace the first attempt used up.
        Admitted before Switch Trust is asked, so a refusal costs no check,
        and run before the send's own transaction, so no database work waits
        on Switch Trust."""
        active = await trust_is_active(self._trust_client, tenant_id)
        async with tenant_session(self.session_factory, tenant_id) as session:
            room, _ = await self.require_member(session, tenant_id, user, room_id)
            if await self._operation(session, user.id, request_id) is not None:
                return body
            self._admit_into_room(tenant_id, room, user.id, body, command)
            if not active:
                return body
            files: list[tuple[bytes, str, str]] = []
            for upload_id in upload_ids:
                upload = await self._staged_upload(session, user.id, room.id, upload_id)
                blob = await self._media_store.get(session, upload.uri)
                if blob is None:
                    raise ChatError(
                        422,
                        "UPLOAD_NOT_FOUND",
                        f"No file was uploaded to this chat as {upload_id}.",
                    )
                files.append((blob.data, upload.filename, upload.mimetype))

        text_check: TrustCheckResult | None = None
        files_check = AttachmentsVerdict()
        if body.strip() and files:
            text_check, files_check = await asyncio.gather(
                check_message(
                    self._trust_client,
                    self.session_factory,
                    tenant_id=tenant_id,
                    role="user",
                    content=body,
                    room_id=room.id,
                ),
                check_attachments(
                    self._trust_client,
                    self.session_factory,
                    tenant_id=tenant_id,
                    role="user",
                    files=files,
                    room_id=room.id,
                ),
            )
        elif body.strip():
            text_check = await check_message(
                self._trust_client,
                self.session_factory,
                tenant_id=tenant_id,
                role="user",
                content=body,
                room_id=room.id,
            )
        elif files:
            files_check = await check_attachments(
                self._trust_client,
                self.session_factory,
                tenant_id=tenant_id,
                role="user",
                files=files,
                room_id=room.id,
            )

        if text_check is not None and (
            text_check.blocked
            or (
                text_check.outcome == "redacted" and text_check.redacted_content is None
            )
        ):
            categories = (
                ", ".join(sorted({f.category for f in text_check.findings}))
                or "policy violation"
            )
            logger.warning(
                "Chat message from user %s in room %s not posted: Switch Trust "
                "outcome=%s (%s)",
                user.id,
                room.id,
                text_check.outcome,
                categories,
            )
            raise ChatError(
                422,
                "TRUST_BLOCKED",
                f"Switch Trust blocked this message ({categories}). Nothing was sent.",
            )
        if files_check.blocked:
            reasons = "; ".join(files_check.block_reasons)
            logger.warning(
                "Chat message from user %s in room %s not posted: Switch Trust "
                "blocked its files: %s",
                user.id,
                room.id,
                reasons,
            )
            raise ChatError(
                422,
                "TRUST_BLOCKED",
                f"Switch Trust blocked this message: {reasons}. Nothing was sent.",
            )
        if text_check is not None and text_check.redacted_content is not None:
            body = text_check.redacted_content
        annotation = trust_annotation(text_check) if text_check is not None else None
        notes = [*([annotation] if annotation is not None else []), *files_check.notes]
        if notes:
            notes_text = "\n".join(notes)
            body = f"{body}\n\n{notes_text}" if body.strip() else notes_text
        return body

    async def _admit_media(
        self, session: AsyncSession, user_id: str, sizes: list[int]
    ) -> None:
        """Refuse files past the limits on one post, one person's bytes or
        the workspace's stored total (`media_limits.py`), as a ChatError."""
        try:
            await self._router.media_limits.admit(
                session, user_id, sizes, actor="human"
            )
        except MediaRateLimited as error:
            raise ChatError(429, "RATE_LIMITED", str(error)) from error
        except WorkspaceMediaFull as error:
            raise ChatError(422, "MEDIA_QUOTA_FULL", str(error)) from error
        except MediaPostTooLarge as error:
            raise ChatError(422, "ATTACHMENT_REFUSED", str(error)) from error

    def _admit_message(self, user_id: str, body: str, command: str | None) -> None:
        """Refuse a message too long or sent too fast, as a ChatError. A
        typed room command is held to the same allowance, except one that
        stops an agent (`SendLimits.admit_command`)."""
        limits = self._router.send_limits
        try:
            if command is None:
                limits.admit(user_id, body, actor="human")
            else:
                limits.admit_command(user_id, command, body, actor="human")
        except MessageTooLong as error:
            raise ChatError(422, "MESSAGE_TOO_LONG", str(error)) from error
        except SendRateLimited as error:
            raise ChatError(429, "RATE_LIMITED", str(error)) from error

    async def _require_room_to_stage(
        self,
        session: AsyncSession,
        tenant_id: str,
        user_id: str,
        key: str,
        filename: str,
        size: int,
    ) -> None:
        """Refuse a new file past the person's allowance of staged, unsent
        files. Their uploads are counted one at a time, so two at once cannot
        both slip under it."""
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"chat-staged-uploads:{tenant_id}:{user_id}"},
        )
        count, total = (
            await session.execute(
                select(
                    func.count(),
                    func.coalesce(
                        func.sum(ChatOperation.result["size"].astext.cast(BigInteger)),
                        0,
                    ),
                ).where(
                    ChatOperation.tenant_id == tenant_id,
                    ChatOperation.user_id == user_id,
                    ChatOperation.kind == "upload",
                    ChatOperation.request_id != key,
                    ~exists().where(
                        MessageAttachment.tenant_id == ChatOperation.tenant_id,
                        MessageAttachment.uri == ChatOperation.result["uri"].astext,
                    ),
                )
            )
        ).one()
        expiry = _duration(self._staged_upload_ttl)
        if count >= self._staged_upload_max_files:
            raise ChatError(
                422,
                "ATTACHMENT_REFUSED",
                f"'{filename}' was not uploaded: you already have {count} files "
                "uploaded to your chats and not sent, the most Switch keeps for "
                "you at once. Send them in a message, or wait: a file no message "
                f"uses is deleted {expiry} after it was uploaded.",
            )
        if total + size > self._staged_upload_max_bytes:
            raise ChatError(
                422,
                "ATTACHMENT_REFUSED",
                f"'{filename}' was not uploaded: your files uploaded to your chats "
                f"and not sent come to {total} bytes, and with this one's {size} "
                f"they would pass the {self._staged_upload_max_bytes}-byte limit. "
                "Send them in a message, or wait: a file no message uses is "
                f"deleted {expiry} after it was uploaded.",
            )

    async def _staged_upload(
        self, session: AsyncSession, user_id: str, room_id: str, upload_id: str
    ) -> StagedUpload:
        operation = await self._operation(session, user_id, _upload_key(upload_id))
        if (
            operation is None
            or operation.kind != "upload"
            or operation.room_id != room_id
        ):
            raise ChatError(
                422,
                "UPLOAD_NOT_FOUND",
                f"No file was uploaded to this chat as {upload_id}.",
            )
        return _staged(upload_id, operation)

    async def _thread_root(
        self, session: AsyncSession, room: Room, thread_root_id: str | None
    ) -> str | None:
        """The thread a reply goes in: a mid-thread message names its root."""
        if thread_root_id is None:
            return None
        found = await self._message_store.list_by_transport_event_ids(
            session, room.id, [thread_root_id]
        )
        if not found:
            raise ChatError(
                422, "THREAD_NOT_FOUND", "The message to reply to is not in this chat."
            )
        return found[0].thread_root_event_id or found[0].transport_event_id

    async def _named_people(
        self,
        session: AsyncSession,
        room: Room,
        user_ids: list[str],
        agent_ids: list[str],
        typed_names: list[str],
        spans: list[dict[str, object]],
    ) -> dict[str, object] | None:
        """What a send records of the mentions it makes (`MENTIONS_KEY`): the
        people's ids, the names whose `@` spans address no agent (the people's
        names and what their spans say), and where each mention is written.
        A name an agent named in the same send also answers to stays the
        agent's."""
        if not user_ids and not spans:
            return None
        names: dict[str, str] = {
            user_id: name
            for user_id, name in (
                await session.execute(
                    select(User.id, User.name)
                    .join(Client, Client.user_id == User.id)
                    .join(ClientRoom, ClientRoom.client_id == Client.id)
                    .where(
                        ClientRoom.room_id == room.id,
                        Client.type == MEMBER_CLIENT_TYPE,
                        User.id.in_(user_ids),
                    )
                )
            ).all()
        }
        if len(names) != len(user_ids):
            raise ChatError(422, "USER_NOT_IN_CHAT", "That person is not in this chat.")
        aliases = await self._room_store.list_aliases(session, room.id)
        spoken: set[str] = set()
        for agent_id in agent_ids:
            agent = await self._agent_store.get(session, agent_id)
            assert agent is not None
            spoken.add(agent.name.lower())
            if agent_id in aliases:
                spoken.add(aliases[agent_id].lower())
        return {
            "user_ids": user_ids,
            "person_names": sorted(
                {
                    name
                    for name in [*names.values(), *typed_names]
                    if name and name.lower() not in spoken
                }
            ),
            "spans": spans,
        }

    async def _with_mentions(
        self, session: AsyncSession, room: Room, agent_ids: list[str], body: str
    ) -> str:
        """`body` led by an `@name` for each agent it does not already name by
        name or room alias, so every agent decides it was addressed by the
        same rule a typed mention meets."""
        in_room = set(await self._room_store.get_agent_ids(session, room.id))
        if any(agent_id not in in_room for agent_id in agent_ids):
            raise ChatError(422, "AGENT_NOT_IN_CHAT", "That agent is not in this chat.")
        aliases = await self._room_store.list_aliases(session, room.id)
        text = mentionable_text(body)
        missing: list[str] = []
        for agent_id in agent_ids:
            agent = await self._agent_store.get(session, agent_id)
            assert agent is not None
            spoken = [agent.name, *([aliases[agent_id]] if agent_id in aliases else [])]
            if all(mention_regex(name).search(text) is None for name in spoken):
                missing.append(agent.name)
        prefix = " ".join(f"@{name}" for name in sorted(missing))
        if not prefix:
            return body
        return f"{prefix} {body}" if body else prefix


def _card_answered(answer: ChatCardAnswer) -> ChatError:
    return ChatError(
        409,
        "CARD_ANSWERED",
        f"This card was already answered by {answer.by} ({answer.label}).",
    )


def _may_use(agent: Agent, user: User, *, room_id: str, group_id: str | None) -> bool:
    """Whether `user` may address `agent` themselves in `room_id` ("" for a
    room not made yet), with no claimed platform account consulted."""
    return allows_on_behalf_of(
        parse_policy(agent.addressing_policy),
        room_id=room_id,
        group_id=group_id,
        user_id=user.id,
        external_user_ids=[],
        owner_user_id=agent.owner_id,
    )


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _span_texts(body: str, spans: list[ChatMention]) -> list[str]:
    """What each span covers in `body`, in the spans' order, or a refusal for
    a span out of bounds, splitting a character, overlapping another, or not
    starting with `@`. Offsets and lengths count UTF-16 code units."""
    units = body.encode("utf-16-le")
    refusal = ChatError(422, "INVALID_MENTION", "A mention does not match the message.")
    end = 0
    for span in sorted(spans, key=lambda each: each.offset):
        if (
            span.offset < end
            or span.length < 1
            or span.offset + span.length > len(units) // 2
        ):
            raise refusal
        end = span.offset + span.length
    texts = []
    for span in spans:
        try:
            text = units[span.offset * 2 : (span.offset + span.length) * 2].decode(
                "utf-16-le"
            )
        except UnicodeDecodeError as exc:
            raise refusal from exc
        if not text.startswith("@"):
            raise refusal
        texts.append(text)
    return texts


def _owns_agent_in_room(user_id: str) -> ColumnElement[bool]:
    """True for a `Room` row holding an agent `user_id` owns."""
    return exists().where(
        room_agents.c.room_id == Room.id,
        room_agents.c.agent_id == Agent.id,
        Agent.owner_id == user_id,
    )


def _owner_joins(user_id: str) -> ColumnElement[bool]:
    """True for a `Room` row `sync_owned_rooms` puts `user_id` in: a chat they
    started through the chats API that holds an agent they own."""
    return and_(
        Room.created_by == user_id,
        Room.metadata_.has_key("chat_operation_id"),
        _owns_agent_in_room(user_id),
    )


def _duration(span: timedelta) -> str:
    """A span in the largest whole unit it fills, for a refusal's words."""
    seconds = int(span.total_seconds())
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size and seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    return f"{seconds} seconds"


def _staged_result(staged: StagedUpload) -> dict[str, object]:
    return {
        "uri": staged.uri,
        "filename": staged.filename,
        "mimetype": staged.mimetype,
        "size": staged.size,
    }


def _staged(upload_id: str, operation: ChatOperation) -> StagedUpload:
    result = operation.result or {}
    return StagedUpload(
        upload_id=upload_id,
        uri=str(result["uri"]),
        filename=str(result["filename"]),
        mimetype=str(result["mimetype"]),
        size=int(str(result["size"])),
    )


_PARAGRAPH_TAG = re.compile(r"</?p>")
_HTML_TAG = re.compile(r"<[A-Za-z/!]")


def _format_of(body: str) -> MessageFormat:
    """Markdown only when rendering it adds more than paragraphs.

    A plain sentence stays plain text, so receivers do not get an HTML body
    that says nothing the text does not.
    """
    rendered = _PARAGRAPH_TAG.sub("", markdown.markdown(body))
    return "markdown" if _HTML_TAG.search(rendered) else "text"


def _parts(
    body: str,
    uploads: list[StagedUpload],
    *,
    sender_name: str,
    thread_root_id: str | None,
    group_id: str,
) -> list[dict[str, object]]:
    """The events a send is made of.

    Text alone is one message. With files, the text rides as the caption on
    the first and the rest are bare media events; more than one file shares
    a group so receivers can show them as one post.
    """
    if not uploads:
        return [
            message_content(
                body,
                sender_name=sender_name,
                format=_format_of(body),
                thread_root_id=thread_root_id,
            )
        ]
    total = len(uploads)
    return [
        media_content(
            upload.uri,
            upload.filename,
            upload.mimetype,
            upload.size,
            sender_name=sender_name,
            msgtype="m.image" if upload.mimetype.startswith("image/") else "m.file",
            caption=body if index == 0 and body.strip() else None,
            thread_root_id=thread_root_id,
            group=(
                {"id": group_id, "index": index, "total": total} if total > 1 else None
            ),
        )
        for index, upload in enumerate(uploads)
    ]

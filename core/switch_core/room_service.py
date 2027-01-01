"""Room lifecycle: provisioning, membership, and bridge binding.

Invite and kick calls write on their own database session, separate from the
caller's, and the two commit independently. That splits atomicity, and the
split has a deliberate direction: **transport membership must never exceed
what the database records.** Write the membership row before inviting; revoke
the transport membership before dropping the row. A crash in the window then
leaves an agent Switch believes is a member but which cannot see the room —
under-privileged, visible, and repairable — rather than one silently reading a
room Switch has no record of it being in.

`reconcile_room_clients` closes that window at startup: a member with no
`room_clients` row is (re-)invited, invites being idempotent.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.aliases import validate_alias_format, validate_alias_map
from switch_core.authz import (
    VISIBILITIES,
    Principal,
    require_group_filing,
)
from switch_core.bridges.collaboration.models import (
    BridgeOperationError,
    ChannelCreationUnsupported,
    ChannelInUse,
    ChannelType,
    CreatedChannel,
    PrivateChannelBindRefused,
    PrivateChannelOwnerMissing,
    RetireOutcome,
)
from switch_core.bridges.resource.service import ResourceService
from switch_core.chats import ROOM_KIND_KEY, is_console_chat
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import AdminMessageType
from switch_core.clients.client_lifecycle_service import ClientLifecycleService
from switch_core.db.audit import AuditAction, record_audit_event, request_actor
from switch_core.db.models import (
    Client,
    ClientRoom,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    Room,
    RoomGroup,
    RoomRole,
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
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_role_store import validate_role_name
from switch_core.db.stores.room_store import (
    LINKED_CHANNEL_NAME_KEY,
    NAME_SOURCE_KEY,
    RoomStore,
    readable_by,
)
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.decision.routing import RoomRouting, RoutingMode, routing_metadata
from switch_core.provisioning import Provisioning
from switch_core.quotas import (
    UNLIMITED,
    CreationQuotas,
    require_room_room,
    require_unarchive_room,
    utc_now,
)
from switch_core.room_policy import (
    FIXED_MEMBERSHIP,
    PRIVATE_CHANNELS,
    channel_is_public,
    visibility_for_channel,
    visible_from_outside,
)
from switch_core.telemetry import TelemetryService, emit_safely
from switch_core.telemetry.ages import age_days
from switch_core.telemetry.attribution import current_attribution
from switch_core.telemetry.buddies import Buddy, as_owners, find_buddy
from switch_core.telemetry.milestones import reach
from switch_core.telemetry.service import emit_safely_as
from switch_core.telemetry.snapshot import (
    normalise_actor_kind,
    normalise_channel_type,
    normalise_platform,
    room_had_human_activity,
)
from switch_core.telemetry.templates import template_of_room
from switch_core.tenant_context import tenant_scope

if TYPE_CHECKING:
    from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
    from switch_core.bridges.collaboration.lifecycle_service import (
        CollaborationBridgeLifecycleService,
    )
    from switch_core.chats.service import ChatService
    from switch_core.transport.room_cache import RoomDeliveryCache

logger = logging.getLogger(__name__)


def _in_bound_tenant[T](row: T | None) -> T | None:
    bound = require_tenant_id()
    if row is None or getattr(row, "tenant_id", None) != bound:
        return None
    return row


async def _announce_connection(
    collaboration_core: CollaborationCore, external_channel_id: str, room_id: str
) -> None:
    """Tell a channel just bound to a room that it is connected to Switch.

    Best effort: the binding has committed and stands either way, and a
    notice that did not post stays owed, so the bridge's start-up sweep tells
    the channel later."""
    try:
        await collaboration_core.announce_connection(external_channel_id)
    except Exception:
        logger.warning(
            "Room %s is bound to channel %s, but the channel could not be told "
            "it is connected to Switch; the bridge tells it when it next starts",
            room_id,
            external_channel_id,
            exc_info=True,
        )


@dataclass(frozen=True)
class TakenOver:
    """A room moved onto another connection of its own channel
    (`RoomService.take_over_room`): where it came from, and the people its
    old connection had in it, for the new one to bring in."""

    room_id: str
    transport_room_id: str
    tenant_id: str
    from_bridge_id: str
    from_display_name: str
    people: list[ExternalUser]
    #: False when something after the room was bound to the new connection
    #: failed (logged where it failed): the room still moved.
    complete: bool


@dataclass(frozen=True)
class RemovalMiss:
    """Someone a removal did not take out: `not_in_room`, nobody in the room
    goes by that name; `platform_refused`, the platform would not remove them
    from its channel, so they stay in the room too, until someone removes
    them there."""

    name: str
    reason: Literal["not_in_room", "platform_refused"]


SYSTEM_CLIENT_TYPES = ("observe", "admin")

# Rooms whose memberships `reconcile_room_clients` reads in one query, kept
# well under Postgres' limit on bound parameters.
RECONCILE_BATCH_SIZE = 1000


class LinkedRoomSpec(BaseModel):
    target_room_id: str
    label: str


class RoleSpec(BaseModel):
    name: str
    instructions: str
    exclusive: bool = False


def _listed(names: list[str]) -> str:
    """ "Ada", "Ada and Bea", "Ada, Bea and Cy"."""
    if len(names) < 3:
        return " and ".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


class RoomCreateConfig(BaseModel):
    name: str
    description: str
    agent_ids: list[str] | None = None
    agent_names: list[str] | None = None
    # Per-agent opt-in: the identifiers (same space as agent_ids/agent_names)
    # of selected agents whose subagents (child agents) should also be added.
    # A subset of the selection — only these parents are expanded, not all.
    include_subagents_for: list[str] | None = None
    # Per-agent opt-in: the identifiers (same space as agent_ids/agent_names)
    # of selected agents that should receive `room_join` and `room_leave` events in this room.
    # Agents not listed keep the default (off).
    join_event_listeners: list[str] | None = None
    user_names: list[str] | None = None
    # A direct room's one user, as their account id on the bridge, when the
    # caller already knows it (a linked identity). Used instead of resolving
    # `user_names[0]`, a name two accounts can share after a rename.
    user_external_id: str | None = None
    channel_type: ChannelType | None = None
    bridge_id: str | None = None
    # Opt out of the instance default bridge and create a room with no external
    # channel. Only meaningful when ``bridge_id`` is unset: omitting the bridge
    # now means "use the default", so making a room agent-only has to be said
    # rather than implied.
    internal_only: bool = False
    external_channel_id: str | None = None
    instructions: str | None = None
    observe_config: dict[str, object] | None = None
    admin_mode: bool = False
    created_by: str | None = None
    # Set when an agent operation creates the room; see the `Room` columns.
    created_by_agent_id: str | None = None
    parent_room_id: str | None = None
    run_id: str | None = None
    kickoff_hash: str | None = None
    # The template the room came from, for runs to show; see `Room`.
    template_name: str | None = None
    # Optional group to file the room under at creation (navigation layer).
    group_id: str | None = None
    # Authorization owner (the acting user, or an agent's owner for MCP-created
    # rooms). `created_by` is immutable audit; `owner_id` is what `can()` reads.
    owner_id: str | None = None
    # Who may see the room: "public" (everyone in the workspace) or "private"
    # (those taking part and its owner). Left unset, the room takes it
    # from its channel: see `visibility_for_channel`. A room carries no write
    # visibility of its own any more; changing a room is its owner's
    # (`room_policy`), so every room is stored write-private.
    read_visibility: str | None = None
    # Attachments applied after the room is provisioned. Reference/package
    # access is checked against ``acting_user_id`` using the same predicates
    # the gateway uses; ``acting_user_id`` is required when any of these are
    # set. Linked rooms have no access check (matching the existing
    # attach_linked_room behaviour).
    reference_ids: list[str] | None = None
    package_ids: list[str] | None = None
    linked_rooms: list[LinkedRoomSpec] | None = None
    # Room-roles to define at creation (assumable instruction bundles).
    roles: list[RoleSpec] | None = None
    # Per-room agent aliases to seed at creation, keyed by agent name → alias.
    # `@<alias>` then addresses that agent in the room like its real name.
    aliases: dict[str, str] | None = None
    acting_user_id: str | None = None
    # False when the caller tells the channel it is connected itself, in the
    # same post as something else it has to say there.
    announce_connection: bool = True
    # Whether the acting person administers the workspace, which filing the
    # room in a group needs, and whether they are the operator, the one
    # standing that reaches what other people keep private: their private
    # references, packages and rooms, and a private channel they are not in.
    acting_is_admin: bool = False
    acting_is_operator: bool = False
    # Not derivable from `created_by`, which holds the *agent's owner* on the
    # agent path. Stamped into the room's metadata so it survives. `system` is
    # a channel the platform delivered to the bridge, so it is the one kind
    # whose `external_channel_id` the bridge is not asked to vouch for.
    created_by_kind: Literal["user", "agent", "system"] = "user"
    # Provisioned from a room template rather than created directly.
    from_template: bool = False
    # The given `channel_type` is a default (a template's), not the creator's
    # choice: a private channel the creator cannot be put in falls back to a
    # public one, as an omitted one does (`PUBLIC_NO_LINKED_ACCOUNT`).
    channel_type_is_default: bool = False
    # The Switch Console chat creation this room is for, stamped into the
    # room's metadata in the same insert so a retried creation finds it.
    chat_operation_id: str | None = None
    # The client app's own kind of room (`ROOM_KIND_KEY`), stamped into the
    # room's metadata; None for an ordinary room.
    room_kind: str | None = None
    # Starts the room in Mentions only, as `!follow-ups off` would leave it.
    follow_ups_off: bool = False
    # `{agent_id, body}`: what that agent says as it joins, in place of its
    # usual line. Stamped with the room, so it is there before the agent is.
    agent_greeting: dict[str, str] | None = None
    # The linked channel's name when the room is named after it (a bridge's
    # own room), so it follows the channel's renames (`NAME_SOURCE_KEY`).
    named_after_channel: str | None = None


_MENTIONS_ONLY_METADATA: dict[str, object] = {
    key: value
    for key, value in routing_metadata(
        RoomRouting(RoutingMode.MENTIONS_ONLY, None)
    ).items()
    if value is not None
}


def _acting(config: RoomCreateConfig) -> Principal:
    """Who `config` acts for, as a `Principal`: the person whose read access
    attaching its references and packages takes."""
    if config.acting_user_id is None:
        raise ValueError("acting_user_id is required to attach references or packages")
    return Principal(
        config.acting_user_id,
        is_admin=config.acting_is_admin,
        is_operator=config.acting_is_operator,
    )


class RoomCreateResult(BaseModel):
    """Result of create_room. ``failed_attachments`` collects post-creation
    attachment failures that did not abort room creation (validate-upfront
    catches predictable errors; this list captures races and other
    surprises). Each entry is ``{"kind": ..., "id": ..., "error": ...}``.
    """

    model_config = {"arbitrary_types_allowed": True}

    room: Room
    failed_attachments: list[dict[str, Any]] = []


ROOM_NAME_MAX = 200

#: The `failed_attachments` entry's `id` for a room made public, with no
#: choice made, because its creator has no linked account to put in a private
#: channel on that app.
PUBLIC_NO_LINKED_ACCOUNT = "public_no_linked_account"

# How a refusal names a channel that only its members can read.
_CHANNEL_WORDS = {
    "channel_private": "private channel",
    "group": "group conversation",
    "direct": "direct message",
    "lobby": "direct message with the Switch app",
}


class MembershipFixed(ValueError):
    """Who is in a direct or group conversation is not changed from outside it."""


# The most agents one room holds, however they are added. Every message in a
# room is decided for each agent in it, inside its writer's transaction.
ROOM_AGENTS_MAX = 50


class RoomAgentsFull(ValueError):
    """Adding these agents would take a room past `ROOM_AGENTS_MAX`."""


def require_room_agents_fit(present: int, adding: int) -> None:
    """Raise `RoomAgentsFull` if a room holding `present` agents cannot take
    `adding` more. A room already past the limit keeps its agents, and takes
    none."""
    if adding and present + adding > ROOM_AGENTS_MAX:
        raise RoomAgentsFull(
            f"A room holds at most {ROOM_AGENTS_MAX} agents. This one has "
            f"{present}, and adding {adding} would make {present + adding}. "
            "Remove agents it no longer needs, or use another room."
        )


def require_membership_changeable_from_outside(room: Room) -> None:
    """Raise `MembershipFixed` for a direct or group conversation.

    Its platform fixes who is in it, and a direct one is one person and one
    agent by rule, so its agents and people are changed only from inside it:
    by its platform, by the commands its own participants post in it, and for
    a Switch Console chat through the chat's own routes. The Gateway's room
    routes, the agent tools and a template's `join:` act from outside, and
    refuse it."""
    if room.channel_type in FIXED_MEMBERSHIP:
        raise MembershipFixed(
            f"This is a {room.channel_type} conversation: who is in it is fixed "
            "by its platform, so its agents and people can't be changed from "
            "outside it."
        )


async def take_agents_out_of_room(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    provisioning: Provisioning,
    room_store: RoomStore,
    room: Room,
    agent_ids: list[str],
    transport_user_ids: list[str],
    removed_by: str | None,
) -> int:
    """Take agents out of one room: their memberships, the departure each
    one announces, and the wake-up that stops a live client reading the
    room. How many `room_agents` rows went. The caller tells the room's
    listeners (`RoomService.room_agents_changed`, `room_changed`).

    Both records of the membership go before the wake-up. `kick_user` takes
    `client_rooms`; `room_agents` is the one `get_rooms_for_agent` reads, so
    a client reacting to the kick by re-reading its rooms must not still
    find this one. The departure each removal announces goes in the same
    transaction, written by whichever call removed the `client_rooms` row.
    """
    with tenant_scope(room.tenant_id):
        departed: list[Callable[[], None]] = []
        async with session_factory() as session:
            for transport_user_id in transport_user_ids:
                departed.append(
                    await provisioning.record_leave(
                        session,
                        room.transport_room_id,
                        transport_user_id,
                        removed_by=removed_by,
                    )
                )
            removed = await room_store.remove_agents(session, room.id, agent_ids)
            await session.commit()
        for announce in departed:
            announce()

        for transport_user_id in transport_user_ids:
            await provisioning.kick_user(room.transport_room_id, transport_user_id)
    return removed


class RoomService:
    # Class-level defaults so a caller that builds this without `__init__` —
    # several tests assemble a minimal instance directly — still has the
    # attributes. Telemetry is genuinely optional here; `emit_safely` treats
    # None as "report nothing".
    _telemetry: TelemetryService | None = None
    _quotas: CreationQuotas = UNLIMITED
    _room_agents_listeners: tuple[Callable[[str, list[str]], Awaitable[None]], ...] = ()
    _room_listeners: tuple[
        tuple[Callable[[str, str, list[str]], None], Callable[[str, list[str]], None]],
        ...,
    ] = ()
    _people_left_listeners: tuple[
        Callable[[str, str, list[str]], Awaitable[None]], ...
    ] = ()
    _chats: ChatService | None = None

    def __init__(
        self,
        *,
        provisioning: Provisioning,
        room_store: RoomStore,
        agent_store: AgentStore,
        client_lifecycle: ClientLifecycleService,
        collab_lifecycle: CollaborationBridgeLifecycleService,
        collab_bridge_store: CollaborationBridgeStore,
        resource_service: ResourceService,
        session_factory: async_sessionmaker[AsyncSession],
        room_cache: RoomDeliveryCache,
        telemetry: TelemetryService | None = None,
    ) -> None:
        self._provisioning = provisioning
        self._room_store = room_store
        self._agent_store = agent_store
        self._client_lifecycle = client_lifecycle
        self._collab_lifecycle = collab_lifecycle
        self._collab_bridge_store = collab_bridge_store
        self._resource_service = resource_service
        self._session_factory = session_factory
        # Optional because several tests and tooling build a RoomService
        # without one; `emit_safely` treats None as "report nothing".
        self._telemetry = telemetry
        # The shared delivery read; told when a room goes.
        self._room_cache = room_cache

    @property
    def provisioning(self) -> Provisioning:
        """How memberships are written: for a removal made outside this
        service through the same single-room steps (`room_moderation.py`)."""
        return self._provisioning

    @property
    def room_store(self) -> RoomStore:
        return self._room_store

    def on_room_changed(
        self,
        listener: Callable[[str, str, list[str]], None],
        batch: Callable[[str, list[str]], None],
    ) -> None:
        """Call `listener(tenant_id, room_id, [])` once a room is created,
        archived or unarchived, or its agents change (`room_changes`), and
        `batch(tenant_id, room_ids)` once for many rooms that changed together
        (`rooms_changed`). Neither may block.

        `batch` reads the whole set in one session: a listener called once per
        room of a large batch would ask for that many connections at once."""
        self._room_listeners = (*self._room_listeners, (listener, batch))

    def room_changed(self, tenant_id: str, room_id: str) -> None:
        for listener, _ in self._room_listeners:
            try:
                listener(tenant_id, room_id, [])
            except Exception:
                logger.exception("Room listener failed for room %s", room_id)

    def rooms_changed(self, tenant_id: str, room_ids: Collection[str]) -> None:
        """`room_changed` for many rooms at once, such as a bulk change an
        admin confirmed: each listener hears the whole set in one call."""
        rooms = list(dict.fromkeys(room_ids))
        if not rooms:
            return
        for _, batch in self._room_listeners:
            try:
                batch(tenant_id, rooms)
            except Exception:
                logger.exception("Room listener failed for %d rooms", len(rooms))

    def use_quotas(self, quotas: CreationQuotas) -> None:
        """What one workspace and one person may create (`quotas.py`). Set
        by the server as it starts; without it nothing is counted."""
        self._quotas = quotas

    def use_chats(self, chats: ChatService) -> None:
        """How people reach a room with no messaging app: their Switch Console
        membership. Set after construction, since `ChatService` is built on
        this service."""
        self._chats = chats

    @property
    def chats(self) -> ChatService:
        if self._chats is None:
            raise RuntimeError(
                "RoomService has no ChatService (use_chats), so a room with no "
                "messaging app cannot be reached through Switch Console"
            )
        return self._chats

    async def _join_people(
        self,
        tenant_id: str,
        room_id: str,
        user_names: list[str],
        user_ids: list[str],
        *,
        announce: bool,
    ) -> list[str]:
        """`ChatService.join_people`; the names that did not make it."""
        if not user_names and not user_ids:
            return []
        return await self.chats.join_people(
            tenant_id,
            room_id,
            user_names=user_names,
            user_ids=user_ids,
            announce=announce,
        )

    async def tell_added(self, room: Room, names: list[str]) -> None:
        """Say in `room` that `names` were added to it. Only a room no
        messaging app carries is told: a channel's own app says who joined
        it. The line is what makes the room unread for the people in it,
        the one sign someone put in a room gets."""
        if not names:
            return
        verb = "was" if len(names) == 1 else "were"
        await self._tell(room, f"{_listed(names)} {verb} added to this room.")

    async def tell_made_by_agent(self, room: Room, creator_agent_id: str) -> None:
        """`tell_added` for a room an agent made: who made it, and with
        whom. The people it was made for were not there to see it made, so
        this is asked once they are all in it: someone who joins after the
        line starts reading past it."""
        if room.bridge_id is not None:
            return
        async with tenant_session(self._session_factory, room.tenant_id) as session:
            creator = await self._agent_store.get(session, creator_agent_id)
            agents = [
                agent
                for agent_id in await self._room_store.get_agent_ids(session, room.id)
                if agent_id != creator_agent_id
                and (agent := await self._agent_store.get(session, agent_id))
                is not None
            ]
            people = (
                [user.name for user, _ in await self._chats.members(session, room)]
                if self._chats is not None
                else []
            )
        await self.tell_created(
            room,
            creator.display_name or creator.name if creator is not None else None,
            [*people, *(agent.display_name or agent.name for agent in agents)],
        )

    async def tell_created(
        self, room: Room, creator: str | None, names: list[str]
    ) -> None:
        """Say in `room` who made it and with whom, as `tell_added` does."""
        made = (
            f"{creator} created this room"
            if creator is not None
            else "This room was created"
        )
        await self._tell(
            room, f"{made} with {_listed(names)}." if names else f"{made}."
        )

    def _admin(self, tenant_id: str) -> SystemActor | None:
        """The workspace's admin client, which posts Switch's own notices."""
        return next(
            (
                client
                for client in self._client_lifecycle.get_by_type("admin", tenant_id)
                if isinstance(client, SystemActor)
            ),
            None,
        )

    async def _tell(self, room: Room, body: str) -> None:
        if room.bridge_id is not None:
            return
        admin = self._admin(room.tenant_id)
        if admin is None:
            logger.warning(
                "No admin client is running for tenant %s, so room %s was not told: %s",
                room.tenant_id,
                room.id,
                body,
            )
            return
        # The membership is already committed: a line that does not land is
        # reported, and the add stands.
        try:
            with tenant_scope(room.tenant_id):
                await admin.send_admin(
                    room.transport_room_id,
                    body,
                    message_type=AdminMessageType.ROOM_MEMBERSHIP,
                    thread_root_id=None,
                )
        except Exception:
            logger.warning("Could not tell room %s: %s", room.id, body, exc_info=True)

    async def _tell_channel_setup(self, room: Room, note: str) -> None:
        """Say in `room` what has to be done on the platform before Switch can
        post in the channel just made for it (`CreatedChannel.setup_note`).

        Posted for whoever looks at the room in Switch, since the channel is
        the one place the note cannot reach. The channel is already made and
        bound, so a note that does not post is logged and the room stands."""
        admin = self._admin(room.tenant_id)
        if admin is None:
            logger.error(
                "No admin client is running for tenant %s, so room %s was not told: %s",
                room.tenant_id,
                room.id,
                note,
            )
            return
        try:
            with tenant_scope(room.tenant_id):
                await admin.send_admin(
                    room.transport_room_id,
                    f"⚠️ {note}",
                    message_type=AdminMessageType.CHANNEL_SETUP,
                    thread_root_id=None,
                )
        except Exception:
            logger.error("Could not tell room %s: %s", room.id, note, exc_info=True)

    def on_room_agents_changed(
        self, listener: Callable[[str, list[str]], Awaitable[None]]
    ) -> None:
        """Call `listener(tenant_id, room_ids)` after the agents of those
        rooms change."""
        self._room_agents_listeners = (*self._room_agents_listeners, listener)

    async def room_agents_changed(self, tenant_id: str, room_ids: list[str]) -> None:
        """Tell the listeners the agents (or their owners) of these rooms
        changed, once for all of them.

        The change itself is already committed, so a listener that fails is
        reported rather than raised; listeners re-read on their own schedule.
        """
        if not room_ids:
            return
        for listener in self._room_agents_listeners:
            try:
                await listener(tenant_id, room_ids)
            except Exception:
                logger.exception(
                    "Room-agents listener failed for %d room(s); it will catch "
                    "up on its next re-read",
                    len(room_ids),
                )

    async def _resolve_agent_ids(self, config: RoomCreateConfig) -> list[str]:
        if config.agent_ids is not None:
            agent_ids = list(config.agent_ids)
            expand_parent_ids = list(config.include_subagents_for or [])
        elif config.agent_names is not None:
            agent_ids = await self._resolve_names_to_ids(config.agent_names)
            expand_parent_ids = (
                await self._resolve_names_to_ids(config.include_subagents_for)
                if config.include_subagents_for
                else []
            )
        else:
            # Neither provided → an agentless room. Still valid: system clients
            # are added below.
            agent_ids = []
            expand_parent_ids = []
        if expand_parent_ids:
            agent_ids = await self._expand_with_children(agent_ids, expand_parent_ids)
        return agent_ids

    async def _resolve_join_event_listeners(self, config: RoomCreateConfig) -> set[str]:
        """Resolve `config.join_event_listeners` to a set of agent ids, in the
        same identifier space (ids or names) the agent selection used."""
        listeners = config.join_event_listeners
        if not listeners:
            return set()
        if config.agent_ids is not None:
            return set(listeners)
        return set(await self._resolve_names_to_ids(listeners))

    async def _expand_with_children(
        self, agent_ids: list[str], parent_ids: list[str]
    ) -> list[str]:
        """Append the subagents of `parent_ids` to `agent_ids`, de-duplicated.

        Order-preserving: the original ids come first, then any children not
        already present. One level deep — subagents cannot themselves have
        subagents.
        """
        async with self._session_factory() as session:
            children = await self._agent_store.get_children(session, parent_ids)
        result = list(agent_ids)
        seen = set(agent_ids)
        for child in children:
            if child.id not in seen:
                seen.add(child.id)
                result.append(child.id)
        return result

    async def _shown_names(
        self, tenant_id: str, agent_ids: Collection[str]
    ) -> list[str]:
        """The agents as people are shown them: by display name, else name."""
        async with tenant_session(self._session_factory, tenant_id) as session:
            agents = [await self._agent_store.get(session, i) for i in agent_ids]
        return [a.display_name or a.name for a in agents if a is not None]

    async def _resolve_ids_to_names(self, agent_ids: list[str]) -> list[str]:
        async with self._session_factory() as session:
            names = []
            for agent_id in agent_ids:
                agent = await self._agent_store.get(session, agent_id)
                if agent is None:
                    raise ValueError(f"Unknown agent ID: {agent_id}")
                names.append(agent.name)
            return names

    def _validate_dm_room(self, config: RoomCreateConfig, agent_ids: list[str]) -> None:
        """A DM room (channel_type="direct", outbound-created) is strictly 1:1 —
        exactly one agent and exactly one user."""
        if len(agent_ids) != 1:
            raise ValueError(
                f"A DM room requires exactly one agent; got {len(agent_ids)}."
            )
        n_users = len(config.user_names or [])
        if n_users != 1:
            raise ValueError(f"A DM room requires exactly one user; got {n_users}.")

    async def _validate_attachments(self, config: RoomCreateConfig) -> None:
        """Resolve existence + access for refs/packages/linked-rooms before
        provisioning anything. Race-time failures during attach are caught later
        and surfaced via failed_attachments; this catches the common cases
        (bad ids, no access) cheaply.

        Something the caller may not see at all is not found, exactly as an
        unknown id is, so trying ids here confirms nothing; something they may
        see but not attach or link is refused, saying so.
        """
        has_attachments = bool(
            config.reference_ids or config.package_ids or config.linked_rooms
        )
        if not has_attachments:
            return
        if config.reference_ids or config.package_ids:
            if config.acting_user_id is None:
                raise ValueError(
                    "acting_user_id is required to attach references or packages"
                )
        require_tenant_id()
        async with self._session_factory() as session:
            principal = Principal(
                config.acting_user_id,
                is_admin=config.acting_is_admin,
                is_operator=config.acting_is_operator,
            )
            for ref_id in config.reference_ids or []:
                try:
                    await self._resource_service.get_reference_for_user(
                        session, ref_id, principal
                    )
                except PermissionError as e:
                    raise PermissionError(
                        f"User {config.acting_user_id} cannot attach reference {ref_id}"
                    ) from e
            for pkg_id in config.package_ids or []:
                try:
                    await self._resource_service.get_package_for_user(
                        session, pkg_id, principal
                    )
                except PermissionError as e:
                    raise PermissionError(
                        f"User {config.acting_user_id} cannot attach package {pkg_id}"
                    ) from e
            for link in config.linked_rooms or []:
                target = _in_bound_tenant(
                    await self._room_store.get(session, link.target_room_id)
                )
                if target is None or not await self._room_store.visible_room_ids(
                    session, [target.id], readable_by(principal)
                ):
                    raise ValueError(f"Linked room not found: {link.target_room_id}")
                # A link shows its target's name and description in the new
                # room to everyone in it, so linking needs the target to be
                # visible from outside, not only to someone who is in it.
                if not visible_from_outside(principal, target):
                    raise PermissionError(
                        f"User {config.acting_user_id} cannot link to room "
                        f"{link.target_room_id}"
                    )
                if not link.label.strip():
                    raise ValueError("Linked room label must not be empty")

    async def _attach_after_creation(
        self, room_id: str, config: RoomCreateConfig
    ) -> list[dict[str, Any]]:
        """Attach references, packages, and linked rooms to a freshly
        created room. Returns a list of failures (empty on full success).
        """
        failures: list[dict[str, Any]] = []
        async with self._session_factory() as session:
            for ref_id in config.reference_ids or []:
                try:
                    await self._resource_service.attach_reference_to_room(
                        session, room_id, ref_id, principal=_acting(config)
                    )
                except Exception as e:
                    failures.append(
                        {"kind": "reference", "id": ref_id, "error": str(e)}
                    )
            for pkg_id in config.package_ids or []:
                try:
                    await self._resource_service.attach_package_to_room(
                        session, room_id, pkg_id, principal=_acting(config)
                    )
                except Exception as e:
                    failures.append({"kind": "package", "id": pkg_id, "error": str(e)})
            for link in config.linked_rooms or []:
                try:
                    await self._resource_service.attach_linked_room(
                        session,
                        source_room_id=room_id,
                        target_room_id=link.target_room_id,
                        label=link.label,
                    )
                except Exception as e:
                    failures.append(
                        {
                            "kind": "linked_room",
                            "id": link.target_room_id,
                            "error": str(e),
                        }
                    )
            await session.commit()
        return failures

    async def _resolve_bridge_id(self, config: RoomCreateConfig) -> str | None:
        """Pick the bridge for a new room: the one named, else the instance
        default, else none.

        Defaulting to the instance's bridge means a room lands where its humans
        already read without the caller having to know the deployment's
        topology. With no default the room is unbridged, and its humans read it
        in Switch Console. Callers that genuinely want an agent-only room pass
        ``internal_only``.

        A default that is configured but not currently running is reported
        rather than skipped — silently creating an unbridged room would look
        identical to success and only surface much later as a room nobody can
        see.
        """
        if config.bridge_id:
            return config.bridge_id
        if config.internal_only:
            return None

        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            default = await self._collab_bridge_store.get_default(session)
        if default is None or getattr(default, "tenant_id", None) != tenant_id:
            return None

        if self._collab_lifecycle.get(default.id) is None:
            raise ValueError(
                f"Default bridge '{default.display_name}' ({default.id}) is not "
                "running, so the room cannot be bridged. Start the bridge, name "
                "a different bridge_id, or pass internal_only to create an "
                "agent-only room."
            )
        return default.id

    async def _require_tenant_bridge(self, bridge_id: str) -> None:
        """Refuse a bridge id that is not one of the bound tenant's bridges.

        The collaboration lifecycle's registry of running bridges is
        process-wide and holds every tenant's, so finding a bridge there says
        nothing about whether this caller may use it. The bridge's row, read
        under the tenant's row-level security, does. Checked before anything
        is provisioned on the platform behind it.
        """
        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            bridge = await self._collab_bridge_store.get(session, bridge_id)
        if bridge is None or getattr(bridge, "tenant_id", None) != tenant_id:
            raise ValueError(f"Bridge not found: {bridge_id}")
        if self._collab_lifecycle is not None:
            running = self._collab_lifecycle.get(bridge_id)
            if (
                running is not None
                and getattr(running, "tenant_id", tenant_id) != tenant_id
            ):
                raise ValueError(f"Bridge not found: {bridge_id}")

    async def _require_channel_creation(self, bridge_id: str) -> None:
        """Refuse to make a channel on a connection an operator has withheld it
        from, or that lacks what a channel needs (a Teams default team), before
        anything is provisioned.

        A platform that cannot create channels at all is not checked here: its
        own adapter raises, saying so in the platform's terms — naming the bot,
        the link, the step to take — and that is a better error than anything
        this layer could compose.
        """
        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            bridge = await self._collab_bridge_store.get(session, bridge_id)
        if bridge is None or getattr(bridge, "tenant_id", None) != tenant_id:
            raise ValueError(f"Bridge not found: {bridge_id}")
        if bridge.channel_creation_enabled:
            blocker = self._collab_lifecycle.channel_creation_blocker(
                bridge.type, bridge.connection_config or {}
            )
            if blocker is not None:
                raise ChannelCreationUnsupported(blocker)
            return
        raise ChannelCreationUnsupported(
            f"Creating channels is turned off for the '{bridge.display_name}' "
            "messaging app. Create the channel on the platform and add the Switch "
            "app to it — Switch adopts it as a room — or ask an administrator to "
            "allow channel creation for this messaging app."
        )

    async def _require_channel_unused(
        self,
        bridge_id: str,
        external_channel_id: str,
        *,
        except_room_id: str | None = None,
    ) -> None:
        """Refuse a channel another room already uses, before anything is made.

        The unique index on (bridge, channel) is the guarantee; this is what
        lets the common case say so plainly instead of failing on the insert.
        """
        async with self._session_factory() as session:
            existing = await self._room_store.get_by_external_channel(
                session, bridge_id, external_channel_id
            )
        if existing is not None and existing.id != except_room_id:
            raise ChannelInUse(external_channel_id)

    async def _check_existing_channel(
        self,
        collaboration_core: CollaborationCore,
        bridge_id: str,
        external_channel_id: str,
        *,
        acting_user_id: str | None,
        acting_is_operator: bool,
        except_room_id: str | None = None,
    ) -> None:
        """Everything asked of a channel named by id before a room is bound to
        it: it is this bridge's to bind, no other room uses it, the platform
        says it exists and the Switch app is in it, and, for a private
        channel, the person binding it may read it
        (`_require_private_channel_access`).

        Whose it is comes first. On a connection shared between organisations
        another organisation's channel id is not this bridge's, and asking
        whether a room uses it before refusing would tell the caller that one
        does.
        """
        adapter = collaboration_core.adapter
        await adapter.require_bindable_channel(external_channel_id)
        await self._require_channel_unused(
            bridge_id, external_channel_id, except_room_id=except_room_id
        )
        await adapter.check_channel_usable(external_channel_id)
        await self._require_private_channel_access(
            collaboration_core,
            bridge_id,
            external_channel_id,
            acting_user_id=acting_user_id,
            acting_is_operator=acting_is_operator,
        )

    async def _require_private_channel_access(
        self,
        collaboration_core: CollaborationCore,
        bridge_id: str,
        external_channel_id: str,
        *,
        acting_user_id: str | None,
        acting_is_operator: bool,
    ) -> None:
        """Refuse to bind a private channel for someone who cannot read it.

        A room bound to a channel receives everything posted there, so binding
        a private one is reading it. The operator may; anyone else, a
        workspace admin included, only when an account they linked to Switch
        and confirmed is in the channel now. Every channel type but a public
        channel counts as private, and a platform that cannot say who is in a
        channel leaves it to the operator. A lookup that fails refuses the
        bind with the platform's reason.
        """
        if acting_is_operator:
            return
        adapter = collaboration_core.adapter
        if channel_is_public(await adapter.get_channel_type(external_channel_id)):
            return
        platform = adapter.platform_name
        if not adapter.checks_channel_membership:
            raise PrivateChannelBindRefused(
                f"Switch can't check who is in a private {platform} channel, so "
                "only the server's operator can connect one to a room."
            )
        accounts = await self._confirmed_accounts(bridge_id, acting_user_id)
        if not accounts:
            raise PrivateChannelBindRefused(
                f"Only a member of the channel can connect a private {platform} "
                f"channel to a room, and you have no {platform} account linked "
                f"to Switch to show you are in it. Link your {platform} account "
                "in Switch Console under Settings → Messaging apps."
            )
        for account in accounts:
            if await adapter.is_channel_member(
                external_channel_id, account.external_user_id
            ):
                return
        raise PrivateChannelBindRefused(
            f"Only a member of the channel can connect a private {platform} "
            f"channel to a room, and the {platform} account linked to you is "
            "not in it. Join the channel first."
        )

    async def _keep_private_channel_private(
        self,
        session: AsyncSession,
        room: Room,
        channel_type: ChannelType,
    ) -> None:
        """Make a room private when it is bound to a channel that is not
        public, in the same transaction as the binding.

        A public room is open to the whole workspace, so one left public on a
        private channel would show that channel's messages to everyone, the
        admin's move as much as anyone's.
        """
        if channel_is_public(channel_type):
            return
        if getattr(room, "read_visibility", "private") == "private":
            return
        await self._room_store.update_fields(
            session, room.id, read_visibility="private"
        )
        room.read_visibility = "private"
        logger.warning(
            "Room %s made private: it is now bound to a %s, whose messages only "
            "the channel's members may read",
            room.id,
            _CHANNEL_WORDS.get(channel_type, channel_type),
        )

    async def _confirmed_accounts(
        self, bridge_id: str, owner_user_id: str | None
    ) -> list[ExternalUser]:
        """The accounts on this bridge that the person ``owner_user_id`` linked
        to Switch and confirmed from, most recently confirmed first."""
        if owner_user_id is None:
            return []
        async with self._session_factory() as session:
            result = await session.execute(
                select(ExternalUser)
                .join(
                    ExternalUserClaim,
                    ExternalUserClaim.external_user_id == ExternalUser.id,
                )
                .where(
                    ExternalUser.bridge_id == bridge_id,
                    ExternalUserClaim.user_id == owner_user_id,
                    ExternalUserClaim.verified_at.is_not(None),
                )
                .order_by(ExternalUserClaim.verified_at.desc())
            )
            return list(result.scalars())

    async def _channel_creator(
        self,
        collaboration_core: CollaborationCore,
        bridge_id: str,
        channel_type: ChannelType,
        owner_user_id: str | None,
        *,
        owner_optional: bool = False,
    ) -> ExternalUser | None:
        """The platform account of the person a new channel is for, to put in
        it; None when there is nobody to put in.

        ``owner_optional`` is for a room an agent makes for people it names:
        see `_private_channel_creator`.

        A public channel is open to anyone, so the person is added only for
        convenience: without a confirmed account, or on a platform where
        joining a public channel means more than the channel
        (`adds_creator_to_public_channel`), the channel is made without them.
        A private channel is the strict case, below.
        """
        if channel_type == "channel_public":
            if not collaboration_core.adapter.adds_creator_to_public_channel:
                return None
            accounts = await self._confirmed_accounts(bridge_id, owner_user_id)
            return accounts[0] if accounts else None
        return await self._private_channel_creator(
            collaboration_core,
            bridge_id,
            channel_type,
            owner_user_id,
            owner_optional=owner_optional,
        )

    async def _private_channel_creator(
        self,
        collaboration_core: CollaborationCore,
        bridge_id: str,
        channel_type: ChannelType,
        owner_user_id: str | None,
        *,
        owner_optional: bool = False,
    ) -> ExternalUser | None:
        """The platform account of the person a new private channel is for;
        None for any other kind of channel.

        A private channel is open only to the people put in it, so the person
        the room is for — its owner, which for a room an agent makes is the
        agent's owner — has to be one of them, or nobody can get in. They are
        found through an account they linked on this bridge and confirmed from
        it. Confirmed only: putting someone in a private channel, or making
        them its owner (Teams), is more than recognising them, so an
        unconfirmed claim is not enough. Refused before the platform is asked
        when there is no such account, so nothing is left behind.

        ``owner_optional`` is set when an agent makes the room for people it
        names: they are who gets in, and the owner's account is only a
        fallback for when none of them can be added, so its absence is not a
        refusal — the platform's own account (bot or admin) made the channel
        and can let people in later. Not where the platform needs an owner
        named as the channel is made (Teams), which still refuses.
        """
        if channel_type != "channel_private":
            return None
        adapter = collaboration_core.adapter
        needs_owner = adapter.private_channel_needs_owner
        platform = adapter.platform_name
        candidates = await self._confirmed_accounts(bridge_id, owner_user_id)
        for candidate in candidates:
            if not needs_owner or adapter.can_own_channel(candidate.external_user_id):
                return candidate
        if owner_optional and not needs_owner:
            return None
        if candidates:
            raise PrivateChannelOwnerMissing(
                f"A private {platform} channel needs an owner, and the {platform} "
                f"account linked to you cannot be made one: {platform} accepts "
                "only an account in your organisation's directory. Link your "
                "work account instead, in Switch Console under Settings → "
                "Messaging apps, or choose a public channel."
            )
        if needs_owner:
            raise PrivateChannelOwnerMissing(
                f"A private {platform} channel needs an owner, and you have no "
                f"{platform} account linked to Switch. Link your {platform} "
                "account first, in Switch Console under Settings → Messaging "
                "apps, or choose a public channel."
            )
        raise PrivateChannelOwnerMissing(
            f"Only the people added to a private {platform} channel can see it, "
            f"and you have no {platform} account linked to Switch to add. Link "
            f"your {platform} account first, in Switch Console under Settings → "
            "Messaging apps, or choose a public channel."
        )

    async def _create_channel(
        self,
        collaboration_core: CollaborationCore,
        bridge_id: str,
        name: str,
        topic: str,
        channel_type: ChannelType,
        *,
        owner_user_id: str | None,
        owner_optional: bool = False,
    ) -> tuple[CreatedChannel, ExternalUser | None]:
        """Make a new channel for a room: the channel, and the account of the
        person it is for when they are to be put in it (`_channel_creator`).

        Where the platform needs a private channel's owner named (Teams) that
        person is made its owner here, which also puts them in it. Elsewhere
        the caller adds them, with `_add_creator_to_channel`, once the room is
        bound to the channel."""
        creator = await self._channel_creator(
            collaboration_core,
            bridge_id,
            channel_type,
            owner_user_id,
            owner_optional=owner_optional,
        )
        adapter = collaboration_core.adapter
        if (
            creator is None
            or channel_type != "channel_private"
            or not adapter.private_channel_needs_owner
        ):
            created = await adapter.create_channel(
                name, topic, channel_type=channel_type
            )
        else:
            created = await adapter.create_channel(
                name,
                topic,
                channel_type=channel_type,
                owner_external_id=creator.external_user_id,
            )
        return created, creator

    @staticmethod
    async def _add_creator_to_channel(
        collaboration_core: CollaborationCore,
        room_id: str,
        transport_room_id: str,
        external_channel_id: str,
        creator: ExternalUser | None,
        channel_type: ChannelType,
    ) -> list[dict[str, Any]]:
        """Put the person a new channel is for into it, and into the room;
        report it, `failed_attachments`-shaped, if the platform would not add
        them.

        Nothing to do without one, or where they were already put in as a
        private channel's owner when it was made (Teams)."""
        if creator is None:
            return []
        adapter = collaboration_core.adapter
        failures: list[dict[str, Any]] = []
        if channel_type != "channel_private" or not adapter.private_channel_needs_owner:
            failed_ids = await adapter.add_users_to_channel(
                external_channel_id,
                [creator.external_username],
                [creator.external_user_id],
            )
            if failed_ids:
                logger.error(
                    "Could not add the creator %s to new %s %s",
                    creator.external_user_id,
                    channel_type,
                    external_channel_id,
                )
                failures.append(
                    {
                        "kind": "user",
                        "id": creator.external_username,
                        "error": "the platform would not add you to the channel",
                    }
                )
                return failures
        await collaboration_core.ensure_external_users_in_room(
            room_id, transport_room_id, [creator.external_user_id]
        )
        return failures

    @staticmethod
    def _creator_left_out(collaboration_core: CollaborationCore) -> Exception:
        """What a room that already existed raises when the platform would not
        put its owner in its new private channel. Such a room has no
        `failed_attachments` to report the miss in, and a private channel its
        owner cannot get into is what was to be avoided. Raised once the room
        is on the channel, so the error says so, and what to do."""
        platform = collaboration_core.adapter.platform_name
        return BridgeOperationError(
            f"The room is now on a new private {platform} channel, but "
            f"{platform} would not add its owner to it, so nobody can get "
            f"in. Add them to the channel in {platform}, or move the room "
            "to a public channel."
        )

    @staticmethod
    def _channel_in_use(
        error: IntegrityError, external_channel_id: str | None
    ) -> Exception:
        """What to raise for a write of a room's channel binding the database
        refused: `ChannelInUse` when it was the one-room-per-channel index —
        another room took the channel between the check and the write — and the
        error itself otherwise."""
        if (
            external_channel_id is not None
            and "uq_rooms_bridge_external_channel" in str(error.orig)
        ):
            return ChannelInUse(external_channel_id)
        return error

    @classmethod
    async def _add_people_to_new_channel(
        cls,
        collaboration_core: CollaborationCore,
        room_id: str,
        transport_room_id: str,
        external_channel_id: str,
        creator: ExternalUser | None,
        channel_type: ChannelType,
        user_names: list[str],
        *,
        creator_is_fallback: bool,
    ) -> list[dict[str, Any]]:
        """Put the people a new channel is for into it and into its room;
        report, `failed_attachments`-shaped, whoever the platform or Switch
        could not add.

        Usually that is its creator (`_add_creator_to_channel`) and the people
        named. With ``creator_is_fallback`` — a room an agent makes for people
        it names — the creator, the agent's owner, is put in only when none of
        the named people could be, so the channel is not left with only the
        platform's own account in it. Where the creator was already made a
        private channel's owner as it was made (Teams), they are in it either
        way.
        """
        adapter = collaboration_core.adapter
        owner_at_creation = (
            channel_type == "channel_private" and adapter.private_channel_needs_owner
        )
        if not creator_is_fallback or owner_at_creation or not user_names:
            failures = await cls._add_creator_to_channel(
                collaboration_core,
                room_id,
                transport_room_id,
                external_channel_id,
                creator,
                channel_type,
            )
            if user_names:
                creator_missed = {failure["id"] for failure in failures}
                failures += await cls._add_users_to_channel(
                    collaboration_core,
                    external_channel_id,
                    [name for name in user_names if name not in creator_missed],
                    already_added=(
                        {creator.external_user_id}
                        if creator is not None and not failures
                        else ()
                    ),
                )
                missed = {failure["id"] for failure in failures}
                await collaboration_core.ensure_users_in_room(
                    room_id,
                    transport_room_id,
                    [name for name in user_names if name not in missed],
                )
            return failures

        failures = await cls._add_users_to_channel(
            collaboration_core, external_channel_id, user_names
        )
        missed = {failure["id"] for failure in failures}
        await collaboration_core.ensure_users_in_room(
            room_id,
            transport_room_id,
            [name for name in user_names if name not in missed],
        )
        if any(name not in missed for name in user_names):
            return failures
        logger.info(
            "None of the %d people named for new %s %s could be added; adding "
            "the room's owner instead",
            len(set(user_names)),
            channel_type,
            external_channel_id,
        )
        failures += await cls._add_creator_to_channel(
            collaboration_core,
            room_id,
            transport_room_id,
            external_channel_id,
            creator,
            channel_type,
        )
        return failures

    @staticmethod
    async def _add_users_to_channel(
        collaboration_core: CollaborationCore,
        external_channel_id: str,
        user_names: list[str],
        *,
        already_added: Collection[str] = (),
    ) -> list[dict[str, Any]]:
        """Add the room's people to its channel; report who did not make it.

        ``already_added`` holds the platform ids of anyone put in the channel
        already (the creator of a new one), who is not asked for twice.

        Returns ``failed_attachments``-shaped entries, because that is what this
        is: a post-creation step that can partly fail without the room being
        wrong. Two ways to miss — Switch not knowing the person on this bridge,
        and the platform refusing to add them — and both used to disappear into
        a log line, leaving a room that silently lacked the people it was asked
        for.
        """
        resolved = await collaboration_core.resolve_external_user_id_map(user_names)
        failures: list[dict[str, Any]] = [
            {
                "kind": "user",
                "id": name,
                "error": "no account with this name is known on the bridge",
            }
            for name in user_names
            if name not in resolved
        ]
        # Paired positionally by contract, so build both from the same mapping
        # rather than passing the caller's full name list beside a shorter list
        # of ids — an adapter that zips them would otherwise mis-attribute.
        names = [name for name in resolved if resolved[name] not in already_added]
        if not names:
            return failures
        failed_ids = await collaboration_core.adapter.add_users_to_channel(
            external_channel_id, names, [resolved[name] for name in names]
        )
        names_of: dict[str, list[str]] = {}
        for name in names:
            names_of.setdefault(resolved[name], []).append(name)
        failures.extend(
            {
                "kind": "user",
                "id": name,
                "error": "the platform would not add them to the channel",
            }
            for external_id in dict.fromkeys(failed_ids)
            for name in names_of.get(external_id, [external_id])
        )
        return failures

    @staticmethod
    async def _ensure_channel_capture(
        collaboration_core: CollaborationCore,
        external_channel_id: str,
        channel_type: ChannelType,
    ) -> None:
        """Establish server-side message capture for a channel bound to a room.

        Provisioning a channel subscribes to it on the way past, but binding one
        that already exists does not — and on a bridge whose capture is a
        per-channel subscription (Teams, via Graph) that leaves the room
        receiving only what @mentions the bot, until the bridge next restarts
        and its startup reconciliation notices. A no-op for adapters whose
        capture is a single bridge-wide stream, and idempotent for those where
        it is not.
        """
        await collaboration_core.adapter.ensure_channel_subscriptions(
            [(external_channel_id, channel_type)]
        )

    async def create_room(self, config: RoomCreateConfig) -> RoomCreateResult:
        return await self._create_room(config, platform_delivered=False)

    async def adopt_platform_channel(
        self, config: RoomCreateConfig
    ) -> RoomCreateResult:
        """Create a room for a channel the platform just delivered to its bridge.

        Unlike `create_room`, this skips `_check_existing_channel` because the
        bridge received the channel directly from the platform rather than from
        a caller-supplied `external_channel_id`.
        """
        if (
            config.bridge_id is None
            or config.external_channel_id is None
            or config.created_by_kind != "system"
        ):
            raise ValueError(
                "adopt_platform_channel requires bridge_id, external_channel_id, "
                "and created_by_kind='system'"
            )
        return await self._create_room(config, platform_delivered=True)

    async def _create_room(
        self, config: RoomCreateConfig, *, platform_delivered: bool
    ) -> RoomCreateResult:
        await self._validate_attachments(config)
        # Before anything is provisioned: a name refused after the channel and
        # the room exist would leave both behind. Alias collisions need the
        # resolved agents and are checked with them, below.
        for spec in config.roles or []:
            validate_role_name(spec.name)
        for alias in (config.aliases or {}).values():
            validate_alias_format(alias)
        tenant_id = require_tenant_id()
        async with self._session_factory() as session:
            await require_room_room(session, self._quotas, config.created_by, utc_now())
        # Validate the group up front so a bad id fails before we provision a
        # room / external channel. Filing a room in a group needs a workspace
        # admin; checked first, so a refusal does not reveal which groups exist.
        if config.group_id is not None:
            require_group_filing(config.acting_is_admin)
            async with tenant_session(self._session_factory, tenant_id) as session:
                if (
                    _in_bound_tenant(await session.get(RoomGroup, config.group_id))
                    is None
                ):
                    raise ValueError(f"Room group not found: {config.group_id}")
        agent_ids = await self._resolve_agent_ids(config)
        require_room_agents_fit(0, len(set(agent_ids)))
        join_event_listeners = await self._resolve_join_event_listeners(config)
        channel_type = config.channel_type
        external_channel_id = config.external_channel_id
        bridge_id = await self._resolve_bridge_id(config)
        collaboration_core = None
        if bridge_id:
            await self._require_tenant_bridge(bridge_id)
            collaboration_core = self._collab_lifecycle.get(bridge_id)
            if collaboration_core is None:
                raise ValueError(f"Bridge not running: {bridge_id}")

        # A channel the platform delivered to this bridge is its own by
        # construction; one named by the caller has to be shown to be, and to
        # be free and usable — asked even when the caller also gave its type.
        # What it is comes from the platform too, not from the caller: a
        # private channel bound as public would show its messages to the
        # whole workspace.
        bound_by_id = (
            collaboration_core is not None
            and external_channel_id is not None
            and not platform_delivered
        )
        if bound_by_id:
            assert collaboration_core is not None and external_channel_id is not None
            await self._check_existing_channel(
                collaboration_core,
                bridge_id,  # type: ignore[arg-type]
                external_channel_id,
                acting_user_id=config.acting_user_id,
                acting_is_operator=config.acting_is_operator,
            )
            channel_type = await collaboration_core.adapter.get_channel_type(
                external_channel_id
            )
        elif (
            collaboration_core
            and external_channel_id is not None
            and channel_type is None
        ):
            channel_type = await collaboration_core.adapter.get_channel_type(
                external_channel_id
            )

        # Private unless whoever creates the room asks for public: by naming a
        # public channel, or by asking for a public room (`read_visibility`).
        chose = config.read_visibility is not None or (
            channel_type is not None and not config.channel_type_is_default
        )
        if channel_type is None:
            channel_type = (
                "channel_public"
                if config.read_visibility == "public"
                else "channel_private"
            )
        # A room an agent makes for people it names is for them, not for the
        # agent's owner: the owner stays the room's owner in Switch but is put
        # in its channel and room only when none of the named people can be
        # (`_add_people_to_new_channel`).
        for_named_people = config.created_by_kind == "agent" and bool(config.user_names)
        # With no choice made, a private channel its creator cannot be put in
        # would be one nobody can open: it is made public instead, and said so.
        # Never for a template's room: a template run shows no choice before it
        # creates the room, so it is refused and the creator links an account.
        fallback: dict[str, Any] | None = None
        if (
            not chose
            and not config.from_template
            and collaboration_core is not None
            and external_channel_id is None
            and channel_type == "channel_private"
        ):
            try:
                await self._private_channel_creator(
                    collaboration_core,
                    bridge_id,  # type: ignore[arg-type]
                    channel_type,
                    config.owner_id,
                    owner_optional=for_named_people,
                )
            except PrivateChannelOwnerMissing:
                platform = collaboration_core.adapter.platform_name
                channel_type = "channel_public"
                fallback = {
                    "kind": "visibility",
                    "id": PUBLIC_NO_LINKED_ACCOUNT,
                    "error": (
                        f"Made public: you have no {platform} account linked to "
                        "Switch to put in a private channel. Link your account "
                        "to make it private, in Switch Console under Settings → "
                        "Messaging apps."
                    ),
                }

        read_visibility = config.read_visibility or (
            "private"
            if bound_by_id and not channel_is_public(channel_type)
            else visibility_for_channel(channel_type)
        )
        if read_visibility not in VISIBILITIES:
            raise ValueError(
                f"Invalid read_visibility '{read_visibility}' (expected public|private)"
            )
        if (
            collaboration_core is not None
            and read_visibility == "public"
            and (
                channel_type in PRIVATE_CHANNELS
                or (bound_by_id and not channel_is_public(channel_type))
            )
        ):
            raise ValueError(
                f"A room on a {_CHANNEL_WORDS.get(channel_type, channel_type)} "
                "cannot be public: only the channel's members can read the "
                "channel, so the room must be private too. Leave "
                "read_visibility out, or ask for a public channel "
                "(channel_type 'channel_public')."
            )

        is_dm = (
            channel_type == "direct"
            and collaboration_core is not None
            and external_channel_id is None
        )
        if is_dm:
            self._validate_dm_room(config, agent_ids)
        elif config.user_external_id is not None:
            raise ValueError("user_external_id is only for a direct room on a bridge.")
        # What the room is filed as. A direct room whose platform gives it a
        # private channel is a private room from the start: it routes and
        # takes members like one, where a direct room is fixed at its pair.
        room_type: ChannelType = (
            "channel_private"
            if is_dm
            and collaboration_core is not None
            and collaboration_core.adapter.dm_channel_is_private_channel
            else channel_type
        )

        user_external_id = config.user_external_id
        # The name of a channel made here for the room, which the room then
        # follows through the channel's renames (`NAME_SOURCE_KEY`).
        created_channel_name: str | None = None
        # What someone has to do before Switch can post in that channel.
        channel_setup_note: str | None = None
        # The person a new channel is for, put in it below.
        creator: ExternalUser | None = None
        if collaboration_core and external_channel_id is None:
            await self._require_channel_creation(bridge_id)  # type: ignore[arg-type]
            if is_dm:
                user_name = (config.user_names or [])[0]
                async with self._session_factory() as session:
                    agent = await self._agent_store.get(session, agent_ids[0])
                if agent is None:
                    raise ValueError(f"Unknown agent ID: {agent_ids[0]}")
                # The channel is named for people, so by the name they read.
                agent_name = agent.display_name or agent.name
                if user_external_id is None:
                    ext_id_map = await collaboration_core.resolve_external_user_id_map(
                        [user_name]
                    )
                    user_external_id = ext_id_map.get(user_name)
                if user_external_id is None:
                    raise ValueError(
                        f"Cannot create DM room: no user '{user_name}' is known on "
                        "this bridge. The user must have interacted with Switch on "
                        "the platform before a DM can be opened with them."
                    )
                external_channel_id = (
                    await collaboration_core.adapter.create_dm_channel(
                        agent_name=agent_name,
                        user_name=user_name,
                        user_external_id=user_external_id,
                    )
                )
            else:
                created, creator = await self._create_channel(
                    collaboration_core,
                    bridge_id,  # type: ignore[arg-type]
                    config.name,
                    config.description,
                    channel_type,
                    owner_user_id=config.owner_id,
                    owner_optional=for_named_people,
                )
                external_channel_id = created.id
                created_channel_name = created.name
                channel_setup_note = created.setup_note

        # Guard the channel from the moment it exists until the room↔channel
        # mapping is registered. Creating the channel makes the bot auto-join
        # it, which fires an inbound join; without this guard that join would
        # not see the not-yet-committed mapping and would auto-create a second
        # room for the same channel (CHOO-1660).
        if collaboration_core and external_channel_id:
            collaboration_core.begin_provisioning(external_channel_id)
        try:
            transport_room_id = await self._provisioning.create_room(
                config.name, config.description
            )

            room = Room(
                transport_room_id=transport_room_id,
                name=config.name,
                description=config.description,
                channel_type=room_type,
                bridge_id=bridge_id,
                external_channel_id=external_channel_id,
                admin_mode=config.admin_mode,
                instructions=config.instructions,
                observe_config=config.observe_config,
                created_by=config.created_by,
                created_by_agent_id=config.created_by_agent_id,
                parent_room_id=config.parent_room_id,
                run_id=config.run_id,
                kickoff_hash=config.kickoff_hash,
                template_name=config.template_name,
                owner_id=config.owner_id,
                read_visibility=read_visibility,
                write_visibility="private",
                # Nothing else on the row can answer this afterwards.
                metadata_={
                    "created_by_kind": config.created_by_kind,
                    **(
                        {"chat_operation_id": config.chat_operation_id}
                        if config.chat_operation_id is not None
                        else {}
                    ),
                    **(
                        {ROOM_KIND_KEY: config.room_kind}
                        if config.room_kind is not None
                        else {}
                    ),
                    **(_MENTIONS_ONLY_METADATA if config.follow_ups_off else {}),
                    **(
                        {"user_external_id": config.user_external_id}
                        if config.user_external_id is not None
                        else {}
                    ),
                    **(
                        {"agent_greeting": config.agent_greeting}
                        if config.agent_greeting is not None
                        else {}
                    ),
                    **(
                        {
                            NAME_SOURCE_KEY: "channel",
                            LINKED_CHANNEL_NAME_KEY: config.named_after_channel,
                        }
                        if config.named_after_channel is not None
                        else {}
                    ),
                    **(
                        {
                            NAME_SOURCE_KEY: "created",
                            LINKED_CHANNEL_NAME_KEY: created_channel_name,
                        }
                        if created_channel_name is not None
                        else {}
                    ),
                },
            )

            async with tenant_session(self._session_factory, tenant_id) as session:
                creator_uid = config.owner_id or config.created_by
                if creator_uid is not None:
                    creator_sandbox_id = await session.scalar(
                        select(User.sandbox_id).where(User.id == creator_uid)
                    )
                    if creator_sandbox_id is not None:
                        room.sandbox_id = creator_sandbox_id
                        room.read_visibility = "private"
                try:
                    await self._room_store.create(session, room)
                except IntegrityError as error:
                    raise self._channel_in_use(error, external_channel_id) from error
                if config.group_id is not None:
                    await self._room_store.set_group(
                        session,
                        room.id,
                        config.group_id,
                        acting_is_admin=config.acting_is_admin,
                    )
                if agent_ids:
                    await self._room_store.add_agents(
                        session,
                        room.id,
                        agent_ids,
                        join_event_listeners=join_event_listeners,
                    )
                for spec in config.roles or []:
                    session.add(
                        RoomRole(
                            room_id=room.id,
                            name=spec.name,
                            instructions=spec.instructions,
                            exclusive=spec.exclusive,
                        )
                    )
                if config.aliases:
                    await self._seed_aliases(session, room.id, agent_ids, config)
                await record_audit_event(
                    session,
                    tenant_id=room.tenant_id,
                    actor_user_id=config.created_by,
                    action=AuditAction.ROOM_CREATED,
                    target_type="room",
                    target_id=room.id,
                    details={
                        "name": room.name,
                        "created_by_kind": config.created_by_kind,
                        "created_by_agent_id": config.created_by_agent_id,
                        "bridge_id": room.bridge_id,
                        "agent_ids": list(agent_ids),
                    },
                )
                try:
                    await session.commit()
                except IntegrityError as error:
                    raise self._channel_in_use(error, external_channel_id) from error

            if collaboration_core and external_channel_id:
                collaboration_core.add_room_mapping(
                    room.id, transport_room_id, external_channel_id, room.tenant_id
                )
            if bridge_id and external_channel_id:
                self._collab_lifecycle.rooms_changed(bridge_id)
        finally:
            if collaboration_core and external_channel_id:
                collaboration_core.end_provisioning(external_channel_id)

        if collaboration_core and external_channel_id and config.announce_connection:
            await _announce_connection(collaboration_core, external_channel_id, room.id)

        # The room row is durably committed above. Everything from here down —
        # channel capture, invites, adding agents/users on the external
        # platform — is best-effort against another system and can still fail
        # (and, on failure, still propagate out of this call, same as before).
        # Reported here rather than at the end of the function so a failure in
        # any of that does not also make the room's existence go unreported:
        # the row is the thing the event describes, and it is already true.
        #
        # Resolved on its own line, never inside the argument list below: an
        # `await` there is evaluated before `emit_safely` is entered, outside
        # the guard meant to contain it.
        platform = await self._bridge_platform(bridge_id)
        buddy = await self._made_by_buddy(room.tenant_id, config.created_by_agent_id)

        # A room a switch-buddy made is its owner's, as every buddy event is
        # (`telemetry/buddies.py`).
        emit_safely_as(
            self._telemetry,
            "room_created",
            as_owners(buddy.owner) if buddy is not None else current_attribution(),
            {
                "room_ref": room.id,
                "template": template_of_room(
                    config.from_template, config.template_name
                ),
                "channel_type": normalise_channel_type(room_type),
                "bridge_platform": platform,
                "agent_count": len(agent_ids),
                "human_count": len(config.user_names or []),
                "has_instructions": config.instructions is not None,
                "created_by_kind": config.created_by_kind,
                "from_template": config.from_template,
                "console_chat": config.chat_operation_id is not None,
                "created_by_buddy": buddy is not None,
            },
        )
        for spec in config.roles or []:
            emit_safely(
                self._telemetry, "room_role_defined", {"exclusive": spec.exclusive}
            )
        self._reach_first_room(config, channel_type, buddy)

        # Only a room a person made counts as activation. Guarded like the
        # emit above it: this runs ahead of the invite, the agent adds and the
        # client joins, so an unguarded raise would leave a committed room
        # nobody is in.
        if self._telemetry is not None and config.created_by_kind == "user":
            try:
                await self._telemetry.emit_milestone(
                    "first_room_created",
                    channel_type=normalise_channel_type(channel_type),
                    bridge_platform=platform,
                )
            except Exception:
                logger.exception(
                    "Could not report the first_room_created milestone for room %s",
                    room.id,
                )

        if collaboration_core and external_channel_id:
            await self._ensure_channel_capture(
                collaboration_core, external_channel_id, channel_type
            )

        # Invite the bridge client before the agent clients so it is joined (and
        # thus replicating) before any agent can post — otherwise messages sent
        # in the gap predate the bridge's join and are dropped by _should_ignore,
        # never reaching the external channel. Mirrors change_bridge's ordering.
        if collaboration_core:
            await self._provisioning.invite_to_room(
                transport_room_id,
                collaboration_core._workspace_consumer_transport_user_id,
            )

        unreachable_users: list[dict[str, Any]] = []
        if (
            collaboration_core
            and external_channel_id
            and channel_type not in ("direct", "group")
        ):
            agent_names = await self._resolve_ids_to_names(agent_ids)
            await collaboration_core.adapter.add_agents_to_channel(
                external_channel_id, agent_names
            )
            unreachable_users = await self._add_people_to_new_channel(
                collaboration_core,
                room.id,
                transport_room_id,
                external_channel_id,
                creator,
                channel_type,
                config.user_names or [],
                creator_is_fallback=for_named_people,
            )

        if bridge_id is None:
            creator_id = (
                config.owner_id or config.created_by
                if not config.internal_only and config.created_by_kind != "system"
                else None
            )
            unreachable_users = [
                {
                    "kind": "user",
                    "id": name,
                    "error": "no single Switch user in this workspace has this name",
                }
                for name in await self._join_people(
                    room.tenant_id,
                    room.id,
                    config.user_names or [],
                    [creator_id] if creator_id else [],
                    announce=False,
                )
            ]

        if collaboration_core and external_channel_id and is_dm and user_external_id:
            await collaboration_core.ensure_external_users_in_room(
                room.id, transport_room_id, [user_external_id]
            )

        agent_clients = self._resolve_agent_clients(agent_ids, room.tenant_id)
        system_clients = self._resolve_system_clients(room.tenant_id)
        all_clients = {**agent_clients, **system_clients}

        await self._invite_clients(transport_room_id, all_clients)

        async with tenant_session(self._session_factory, room.tenant_id) as session:
            for client_id in all_clients:
                await self._room_store.add_client(session, client_id, room.id)
            await session.commit()

        logger.info(
            "Created room %s (%s) with %d agents and %d system clients",
            config.name,
            transport_room_id,
            len(agent_clients),
            len(system_clients),
        )

        if agent_ids:
            await self.room_agents_changed(room.tenant_id, [room.id])

        failed_attachments = unreachable_users + await self._attach_after_creation(
            room.id, config
        )
        if failed_attachments:
            logger.warning(
                "Room %s created with %d attachment failure(s): %s",
                room.id,
                len(failed_attachments),
                failed_attachments,
            )

        self.room_changed(room.tenant_id, room.id)
        if fallback is not None:
            failed_attachments.insert(0, fallback)
        if channel_setup_note is not None:
            await self._tell_channel_setup(room, channel_setup_note)
            failed_attachments.append(
                {
                    "kind": "channel_setup",
                    "id": external_channel_id,
                    "error": channel_setup_note,
                }
            )
        return RoomCreateResult(room=room, failed_attachments=failed_attachments)

    async def _seed_aliases(
        self,
        session: AsyncSession,
        room_id: str,
        agent_ids: list[str],
        config: RoomCreateConfig,
    ) -> None:
        """Validate and persist the config's per-room aliases at creation time."""
        agents = []
        for aid in agent_ids:
            agent = await self._agent_store.get(session, aid)
            if agent is not None:
                agents.append(agent)
        agent_names = [a.name for a in agents]
        role_names = [spec.name for spec in config.roles or []]
        validate_alias_map(
            config.aliases or {},
            agent_names=agent_names,
            role_names=role_names,
        )
        id_by_name = {a.name.lower(): a.id for a in agents}
        for agent_name, alias in (config.aliases or {}).items():
            await self._room_store.set_alias(
                session, room_id, id_by_name[agent_name.lower()], alias
            )

    async def delete_room(
        self, room_id: str, *, retire_channel: bool
    ) -> RetireOutcome | None:
        """Delete a room, and with `retire_channel` retire its platform channel.

        A person deleting a room asks for the channel to go with it; removing a
        whole connection does not, because the bot may already have lost its
        access. Returns what became of the channel, or None when the room has
        none or was not asked to retire it. A channel that could not be retired
        does not stop the room being deleted: it comes back as `failed`.
        """
        require_tenant_id()
        async with self._session_factory() as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            if room is None:
                raise ValueError(f"Room not found: {room_id}")

            bridge_id = room.bridge_id

            client_ids = await self._room_store.get_client_ids(session, room_id)
            agent_count = (
                len(await self._room_store.get_agent_ids(session, room_id))
                if self._telemetry is not None
                else 0
            )

        # Before the delete: the cascade takes the messages with the room.
        was_ever_active = await self._was_ever_active(room.tenant_id, room_id)

        # `kick_user` and the delete below both write rows scoped to this
        # room's tenant (a membership removal, then the room itself), so both
        # bind it — one scope for the whole unit of work rather than one per
        # session opened along the way.
        with tenant_scope(room.tenant_id):
            for client_id in client_ids:
                client = self._client_lifecycle.get(client_id)
                if client:
                    # Nobody is left to read a departure in a room about
                    # to be deleted, and the delete takes its history anyway.
                    await self._provisioning.kick_user(
                        room.transport_room_id,
                        client.transport_user_id,
                        announce=False,
                    )

            channel: RetireOutcome | None = None
            if retire_channel and bridge_id and room.external_channel_id:
                if room.channel_type == "direct":
                    # A direct message cannot be archived or deleted by anyone.
                    channel = RetireOutcome(outcome="kept")
                else:
                    channel = await self._retire_channel(
                        room_id, bridge_id, room.external_channel_id
                    )

            await self._provisioning.delete_room(room.transport_room_id)

            async with self._session_factory() as session:
                await self._room_store.delete(session, room_id)
                await self._record_room_change(
                    session,
                    room,
                    AuditAction.ROOM_DELETED,
                    {"bridge_id": bridge_id},
                )
                await session.commit()

        # Kicking the members above already emptied it if they were all
        # running here; this covers any that were not.
        self._room_cache.invalidate(room.tenant_id, room_id)

        if bridge_id:
            collaboration_core = self._collab_lifecycle.get(bridge_id)
            if collaboration_core:
                collaboration_core.remove_room_mapping(room.id, room.transport_room_id)
            self._collab_lifecycle.rooms_changed(bridge_id)

        logger.info("Deleted room %s", room_id)

        if self._telemetry is None:
            return channel
        emit_safely(
            self._telemetry,
            "room_deleted",
            {
                "room_ref": room.id,
                "bridge_platform": await self._bridge_platform(bridge_id),
                "channel_type": normalise_channel_type(room.channel_type),
                "created_by_kind": normalise_actor_kind(
                    (room.metadata_ or {}).get("created_by_kind")
                ),
                "age_days": age_days(room.created_at),
                "was_ever_active": was_ever_active,
                "agent_count": agent_count,
                "console_chat": is_console_chat(room),
            },
        )
        return channel

    async def _retire_channel(
        self, room_id: str, bridge_id: str, external_channel_id: str
    ) -> RetireOutcome:
        collaboration_core = self._collab_lifecycle.get(bridge_id)
        if collaboration_core is None:
            outcome = RetireOutcome.failed(
                "The messaging app is not running, so Switch could not "
                "reach the channel"
            )
        else:
            try:
                outcome = await collaboration_core.adapter.retire_channel(
                    external_channel_id
                )
            except Exception as e:
                logger.warning(
                    "Retiring channel %s of deleted room %s raised",
                    external_channel_id,
                    room_id,
                    exc_info=True,
                )
                return RetireOutcome.failed(str(e) or type(e).__name__)
        if outcome.outcome == "failed":
            logger.warning(
                "Channel %s of deleted room %s was not retired: %s",
                external_channel_id,
                room_id,
                outcome.reason,
            )
        return outcome

    async def _resolve_names_to_ids(self, agent_names: list[str]) -> list[str]:
        unique_names = list(dict.fromkeys(agent_names))
        async with self._session_factory() as session:
            agents = await self._agent_store.get_by_names(session, unique_names)
        name_to_id = {a.name: a.id for a in agents}
        missing = [n for n in unique_names if n not in name_to_id]
        if missing:
            raise ValueError(f"Unknown agents: {', '.join(missing)}")
        return [name_to_id[n] for n in unique_names]

    async def add_agents_to_room(
        self,
        room_id: str,
        agent_ids: list[str] | None = None,
        agent_names: list[str] | None = None,
        include_subagents_for: list[str] | None = None,
        join_event_listeners: list[str] | None = None,
        added_by_kind: Literal["user", "agent", "system"] = "user",
        with_agents: Callable[[AsyncSession], Awaitable[None]] | None = None,
        once_recorded: Callable[[], Awaitable[None]] | None = None,
    ) -> int:
        """`with_agents` runs in the transaction that records the agents, so
        what it writes commits with them or not at all. `once_recorded` runs
        after that commit and before any agent's membership row is written,
        and only when this call put an agent in: what it posts lands ahead of
        the agents' greetings, which their membership rows set off. Returns
        how many this call put in: of two concurrent adds of one agent, one
        adds it."""
        require_tenant_id()
        by_name = agent_ids is None and agent_names is not None
        if by_name:
            assert agent_names is not None
            agent_ids = await self._resolve_names_to_ids(agent_names)
        if agent_ids is None:
            raise ValueError("Either agent_ids or agent_names must be provided")
        if include_subagents_for:
            agent_ids = await self._expand_with_children(
                agent_ids, include_subagents_for
            )
        listeners: set[str] = set()
        if join_event_listeners:
            listeners = (
                set(await self._resolve_names_to_ids(join_event_listeners))
                if by_name
                else set(join_event_listeners)
            )
        async with self._session_factory() as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            if room is None:
                raise ValueError(f"Room not found: {room_id}")

            existing = await self._room_store.get_agent_ids(session, room.id)

        new_agent_ids = list(
            dict.fromkeys(aid for aid in agent_ids if aid not in existing)
        )
        require_room_agents_fit(len(existing), len(new_agent_ids))
        if not new_agent_ids:
            logger.debug(
                "All agents are already part of the room, existing %s, new agent ids %s, agent ids %s",
                existing,
                new_agent_ids,
                agent_ids,
            )
            return 0

        agent_clients = self._resolve_agent_clients(new_agent_ids, room.tenant_id)

        # One binding for the whole membership change: the two writes below
        # and the invite between them (which itself writes a membership row
        # and an arrival message) all belong to this room's tenant.
        with tenant_scope(room.tenant_id):
            async with self._session_factory() as session:
                inserted = await self._room_store.add_agents(
                    session,
                    room.id,
                    new_agent_ids,
                    join_event_listeners={
                        aid for aid in new_agent_ids if aid in listeners
                    },
                )
                if with_agents is not None:
                    await with_agents(session)
                await session.commit()

            if inserted and once_recorded is not None:
                # Best effort, as the room's other notices are: the agent is
                # recorded, so it is invited whether or not this was said.
                try:
                    await once_recorded()
                except Exception:
                    logger.warning(
                        "Could not say agents %s were added to room %s; "
                        "inviting them anyway",
                        new_agent_ids,
                        room.id,
                        exc_info=True,
                    )
            await self._invite_clients(room.transport_room_id, agent_clients)

            async with self._session_factory() as session:
                for client_id in agent_clients:
                    await self._room_store.add_client(session, client_id, room.id)
                await session.commit()

        if room.bridge_id and room.external_channel_id:
            collaboration_core = self._collab_lifecycle.get(room.bridge_id)
            if collaboration_core:
                agent_names_resolved = await self._resolve_ids_to_names(new_agent_ids)
                await collaboration_core.adapter.add_agents_to_channel(
                    room.external_channel_id, agent_names_resolved
                )

        logger.info("Added %d agents to room %s", len(agent_ids), room_id)
        await self.room_agents_changed(room.tenant_id, [room.id])
        self.room_changed(room.tenant_id, room.id)
        if room.bridge_id is None:
            await self.tell_added(
                room, await self._shown_names(room.tenant_id, inserted)
            )

        if inserted:
            emit_safely(
                self._telemetry,
                "room_agents_added",
                {
                    # Added by this call, not requested: a concurrent add of
                    # the same agent put it in first.
                    "agent_count": len(inserted),
                    "added_by_kind": added_by_kind,
                },
            )
        return len(inserted)

    async def remove_agents_from_room(
        self,
        room_id: str,
        agent_ids: list[str],
        removed_by_kind: Literal["user", "agent", "system"] = "user",
        *,
        removed_by: str | None = None,
    ) -> int:
        """Take agents out of a room, returning how many this call took out.

        `removed_by` is the name of whoever asked, written into the room's
        history with each departure ("X was removed by Y"); None when nobody
        in particular did.
        """
        require_tenant_id()
        async with self._session_factory() as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            if room is None:
                raise ValueError(f"Room not found: {room_id}")

        agent_clients = self._resolve_agent_clients(agent_ids, room.tenant_id)
        removed = await take_agents_out_of_room(
            session_factory=self._session_factory,
            provisioning=self._provisioning,
            room_store=self._room_store,
            room=room,
            agent_ids=agent_ids,
            transport_user_ids=list(agent_clients.values()),
            removed_by=removed_by,
        )

        logger.info("Removed %d agents from room %s", len(agent_ids), room_id)
        await self.room_agents_changed(room.tenant_id, [room.id])
        self.room_changed(room.tenant_id, room.id)

        if removed:
            emit_safely(
                self._telemetry,
                "room_agents_removed",
                {"agent_count": removed, "removed_by_kind": removed_by_kind},
            )
        return removed

    async def _load_room(self, room_id: str) -> Room:
        """A room row, read on the caller's session.

        Deliberately *not* unscoped, even though its callers go on to bind the
        tenant it returns. Every entry point here is a request or an inbound
        event that already has a tenant bound and has already authorised the
        caller against this room, so an unscoped read followed by
        `tenant_session(room.tenant_id)` would be a confused deputy: read a
        row from any tenant, then act as that tenant. Reading it scoped keeps
        the elevation impossible rather than merely unreachable — under
        policies a room the caller may not see is `Room not found`, which is
        the correct answer.

        Nothing is cached: no caller here holds a room for longer than a call.
        """
        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            room = await self._room_store.get(session, room_id)
        if room is None or room.tenant_id != tenant_id:
            raise ValueError(f"Room not found: {room_id}")
        return room

    async def _room_tenant(self, room_id: str) -> str:
        return (await self._load_room(room_id)).tenant_id

    async def update_room(
        self,
        room_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
        admin_mode: bool | None = None,
        read_visibility: str | None = None,
    ) -> None:
        if read_visibility is not None and read_visibility not in VISIBILITIES:
            raise ValueError(
                f"Invalid read_visibility '{read_visibility}' (expected public|private)"
            )
        if name is not None:
            name = name.strip()
            if not name or len(name) > ROOM_NAME_MAX:
                raise ValueError(
                    f"A room's name must be 1 to {ROOM_NAME_MAX} characters."
                )
        room = await self._load_room(room_id)
        if read_visibility == "public" and (
            getattr(room, "bridge_id", None) is not None
            or getattr(room, "external_channel_id", None) is not None
            or getattr(room, "channel_type", None) in FIXED_MEMBERSHIP
            or "retired_bridge" in (getattr(room, "metadata_", None) or {})
        ):
            channel_type = getattr(room, "channel_type", None)
            if channel_type is None:
                raise ValueError(
                    "This room's channel type was never recorded, so Switch cannot "
                    "tell whether the channel is public, and the room cannot be "
                    "public until it is. A workspace admin can look the channel up "
                    "from the private-channel rooms clean-up."
                )
            if not channel_is_public(channel_type):
                raise ValueError(
                    f"A room on a {_CHANNEL_WORDS.get(channel_type, channel_type)} "
                    "cannot be public: only the channel's members can read the "
                    "channel, so the room must be private too."
                )
        tenant_id = room.tenant_id
        async with tenant_session(self._session_factory, tenant_id) as session:
            await self._room_store.update_fields(
                session,
                room_id,
                name=name,
                description=description,
                instructions=instructions,
                admin_mode=admin_mode,
                read_visibility=read_visibility,
            )
            await session.commit()
        self.room_changed(tenant_id, room_id)

    async def take_platform_name(
        self, room_id: str, name: str, channel_name: str
    ) -> None:
        """Name a bridged room after its channel, so it follows the channel's
        renames from now on, and tell whoever sees it."""
        tenant_id = await self._room_tenant(room_id)
        async with tenant_session(self._session_factory, tenant_id) as session:
            await self._room_store.set_platform_name(
                session, room_id, name, channel_name
            )
            await session.commit()
        self.room_changed(tenant_id, room_id)

    async def follow_channel_name(
        self,
        room_id: str,
        *,
        old_name: str,
        new_name: str,
        bridge_display_name: str,
        channel_name_for: Callable[[str], str],
    ) -> bool:
        """Rename a bridged room after its renamed channel when it still follows
        the channel (`RoomStore.follow_channel_name`); False when it does not."""
        tenant_id = await self._room_tenant(room_id)
        async with tenant_session(self._session_factory, tenant_id) as session:
            followed = await self._room_store.follow_channel_name(
                session,
                room_id,
                old_name=old_name,
                new_name=new_name,
                bridge_display_name=bridge_display_name,
                channel_name_for=channel_name_for,
            )
            await session.commit()
        if followed:
            self.room_changed(tenant_id, room_id)
        return followed

    async def record_channel_name(self, room_id: str, channel_name: str) -> None:
        """Keep the linked channel's current name on a room that does not
        follow it, so whoever sees the room can be offered it."""
        tenant_id = await self._room_tenant(room_id)
        async with tenant_session(self._session_factory, tenant_id) as session:
            await self._room_store.record_channel_name(session, room_id, channel_name)
            await session.commit()
        self.room_changed(tenant_id, room_id)

    async def set_join_event_listeners(
        self, room_id: str, settings: dict[str, bool]
    ) -> None:
        """Set, per agent id, whether it receives `room_join` and `room_leave` events in the
        room. `settings` maps agent id → on/off. Raises ValueError if the room
        does not exist or an agent is not a member of it."""
        if not settings:
            return
        tenant_id = await self._room_tenant(room_id)
        async with tenant_session(self._session_factory, tenant_id) as session:
            for agent_id, value in settings.items():
                await self._room_store.set_receives_join_events(
                    session, room_id, agent_id, value
                )
            await session.commit()

    async def update_observe_config(
        self, room_id: str, config: dict[str, object]
    ) -> None:
        tenant_id = await self._room_tenant(room_id)
        async with tenant_session(self._session_factory, tenant_id) as session:
            await self._room_store.update_observe_config(session, room_id, config)
            await session.commit()

    @staticmethod
    async def _record_room_change(
        session: AsyncSession,
        room: Room,
        action: AuditAction,
        details: dict[str, str | None],
    ) -> None:
        """A change to the room as a whole, attributed to whoever the request
        acts for: these run for people, agents and clean-ups alike, and only
        the request knows which."""
        actor_user_id, acting_agent_id = request_actor()
        await record_audit_event(
            session,
            tenant_id=room.tenant_id,
            actor_user_id=actor_user_id,
            action=action,
            target_type="room",
            target_id=room.id,
            details={
                "name": room.name,
                **details,
                "acting_agent_id": acting_agent_id,
            },
        )

    async def require_unarchive(
        self, session: AsyncSession, acting_user_id: str | None, adding: int
    ) -> None:
        """Refuse bringing `adding` archived rooms back past the workspace's
        room quota (`quotas.require_unarchive_room`)."""
        await require_unarchive_room(session, self._quotas, acting_user_id, adding)

    async def set_room_archived(
        self, room_id: str, archived: bool, *, acting_user_id: str | None
    ) -> None:
        """Archive or unarchive a room (metadata-only, reversible).

        Raises ValueError if the room does not exist, and `QuotaExceeded` (a
        ValueError) when bringing it back would pass the workspace's room
        quota (`quotas.py`), which `acting_user_id` may be exempt from.
        """
        # The whole row: archiving reports its age and platform.
        room = await self._load_room(room_id)
        was_archived = room.archived_at is not None
        async with tenant_session(self._session_factory, room.tenant_id) as session:
            if was_archived and not archived:
                await self.require_unarchive(session, acting_user_id, 1)
            await self._room_store.set_archived(session, room_id, archived)
            if archived != was_archived:
                await self._record_room_change(
                    session,
                    room,
                    AuditAction.ROOM_ARCHIVED
                    if archived
                    else AuditAction.ROOM_UNARCHIVED,
                    {},
                )
            await session.commit()
        self.room_changed(room.tenant_id, room_id)

        if not archived or was_archived or self._telemetry is None:
            return
        emit_safely(
            self._telemetry,
            "room_archived",
            {
                "room_ref": room.id,
                "bridge_platform": await self._bridge_platform(room.bridge_id),
                "age_days": age_days(room.created_at),
                "was_ever_active": await self._was_ever_active(room.tenant_id, room_id),
                "console_chat": is_console_chat(room),
            },
        )

    async def set_rooms_archived(
        self,
        tenant_id: str,
        room_ids: Collection[str],
        archived: bool,
        *,
        acting_user_id: str | None,
    ) -> list[str]:
        """`set_room_archived` for many rooms of one tenant: one transaction
        and one `rooms_changed` for them all, so archiving hundreds of rooms
        holds one connection instead of asking for one per room. Returns the
        rooms that changed; an id with no room is left out. Bringing back more
        than the room quota allows refuses them all."""
        async with tenant_session(self._session_factory, tenant_id) as session:
            rooms = list((await self._room_store.get_many(session, room_ids)).values())
            if not archived:
                await self.require_unarchive(
                    session,
                    acting_user_id,
                    sum(1 for room in rooms if room.archived_at is not None),
                )
            await self._room_store.set_archived_many(
                session, [room.id for room in rooms], archived
            )
            await session.commit()
        changed = [room.id for room in rooms]
        self.rooms_changed(tenant_id, changed)

        if not archived or self._telemetry is None:
            return changed
        platforms: dict[str | None, str] = {}
        for room in rooms:
            # Read before the update, which does not touch these rows.
            if room.archived_at is not None:
                continue
            if room.bridge_id not in platforms:
                platforms[room.bridge_id] = await self._bridge_platform(room.bridge_id)
            emit_safely(
                self._telemetry,
                "room_archived",
                {
                    "room_ref": room.id,
                    "bridge_platform": platforms[room.bridge_id],
                    "age_days": age_days(room.created_at),
                    "was_ever_active": await self._was_ever_active(tenant_id, room.id),
                    "console_chat": is_console_chat(room),
                },
            )
        return changed

    async def _made_by_buddy(
        self, tenant_id: str, agent_id: str | None
    ) -> Buddy | None:
        """The switch-buddy that made a room, for `room_created`, or None: with
        no agent, while telemetry is off, and when it cannot be read, as the
        room is already made and a lookup must not fail its creation."""
        if agent_id is None or self._telemetry is None or not self._telemetry.enabled:
            return None
        try:
            async with tenant_session(self._session_factory, tenant_id) as session:
                return await find_buddy(session, tenant_id, agent_id)
        except Exception:
            logger.warning(
                "Could not read whether agent %s is a switch-buddy",
                agent_id,
                exc_info=True,
            )
            return None

    def _reach_first_room(
        self, config: RoomCreateConfig, channel_type: str, buddy: Buddy | None
    ) -> None:
        """A person's `first_room` milestone: a room that is not a direct chat,
        made by them, by a template they ran, or by their switch-buddy. A room
        another agent made, or Switch adopted from a channel, is nobody's."""
        if channel_type == "direct":
            return
        if buddy is not None:
            person, route = buddy.owner, "buddy"
        elif config.created_by_kind == "user":
            person = config.created_by
            route = "template" if config.from_template else "manual"
        else:
            return
        reach(
            self._telemetry,
            self._session_factory,
            person=person,
            milestone="first_room",
            route=route,
            source=current_attribution().source,
        )

    async def _bridge_platform(self, bridge_id: str | None) -> str:
        """The platform a bridge id names, as the telemetry catalogue spells it.

        `none` for an internal-only room; `unknown` for a lookup that failed —
        the two must stay distinct, or a transient error reports a
        Slack-bridged room as internal-only. Never raises: the operations this
        labels must not fail because it did.
        """
        if bridge_id is None or self._telemetry is None:
            return "none"
        try:
            async with self._session_factory() as session:
                bridge = _in_bound_tenant(
                    await self._collab_bridge_store.get(session, bridge_id)
                )
        except Exception:
            logger.warning(
                "Could not resolve the platform of bridge %s for telemetry; "
                "reporting it as unknown.",
                bridge_id,
                exc_info=True,
            )
            return "unknown"
        return normalise_platform(bridge.type if bridge else None)

    async def _was_ever_active(self, tenant_id: str, room_id: str) -> str:
        """Whether a human ever posted in this room: `"true"`, `"false"`, or
        `"unknown"` when the lookup itself failed.

        Asked only on archive/delete, so the cost lands on a rare operation.
        `"unknown"` rather than `"false"` on failure — a count that could not
        run is not evidence the room was never used, which is exactly the
        fact this property exists to carry.
        """
        try:
            async with tenant_session(self._session_factory, tenant_id) as session:
                active = await room_had_human_activity(session, tenant_id, room_id)
        except Exception:
            logger.warning(
                "Could not determine whether room %s was ever active; "
                "reporting it as unknown.",
                room_id,
                exc_info=True,
            )
            return "unknown"
        return "true" if active else "false"

    async def add_users_to_room(
        self,
        room_id: str,
        user_names: list[str],
    ) -> list[str]:
        """Add people to a room; returns the names that did not make it
        (added people are omitted from the result).

        A room on a messaging app takes them by their names there. Two ways
        to miss: the bridge may have no external user for the name — the
        person has not yet signed into that workspace — or the platform may
        refuse to add someone it does know. Both come back here, because to
        the caller they are the same fact: that person is not in the room.

        A room no messaging app carries takes members of its workspace, each
        by their Switch name or the email of their account
        (`ChatService.join_people`); a name that matches nobody there, or more
        than one person, did not make it."""
        require_tenant_id()
        async with self._session_factory() as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            if room is None:
                raise ValueError(f"Room not found: {room_id}")
        if not room.bridge_id:
            return await self._join_people(
                room.tenant_id, room.id, user_names, [], announce=True
            )
        if not room.external_channel_id:
            raise ValueError(f"Room {room_id} has no channel on its messaging app")
        collaboration_core = self._collab_lifecycle.get(room.bridge_id)
        if collaboration_core is None:
            raise ValueError(f"Bridge not running: {room.bridge_id}")
        resolved = await collaboration_core.resolve_external_user_id_map(user_names)
        unresolved = [name for name in user_names if name not in resolved]
        resolved_names = list(resolved.keys())
        failed_ids = await collaboration_core.adapter.add_users_to_channel(
            room.external_channel_id, resolved_names, list(resolved.values())
        )
        names_of: dict[str, list[str]] = {}
        for name in resolved_names:
            names_of.setdefault(resolved[name], []).append(name)
        unresolved.extend(
            name
            for fid in dict.fromkeys(failed_ids)
            for name in names_of.get(fid, [fid])
        )
        failed = set(failed_ids)
        resolved_names = [
            name for name in resolved_names if resolved[name] not in failed
        ]
        people_before = await self._people_in_room(room.id)
        await collaboration_core.ensure_users_in_room(
            room.id, room.transport_room_id, resolved_names
        )
        logger.info("Added %d users to room %s", len(resolved_names), room_id)
        if unresolved:
            logger.warning(
                "Could not resolve %d user(s) on bridge %s for room %s: %s",
                len(unresolved),
                room.bridge_id,
                room_id,
                unresolved,
            )
        # Who joined, not who was named: an unknown name, or someone already
        # in the room, adds nobody.
        if added := max(await self._people_in_room(room.id) - people_before, 0):
            emit_safely(self._telemetry, "room_users_added", {"user_count": added})
        return unresolved

    async def _people_in_room(self, room_id: str) -> int:
        """How many people on its messaging app are members of `room_id`, for
        `room_users_added`. 0 while telemetry is off, when nothing reads it."""
        if self._telemetry is None or not self._telemetry.enabled:
            return 0
        async with self._session_factory() as session:
            return (
                await session.scalar(
                    select(func.count())
                    .select_from(ClientRoom)
                    .join(Client, Client.id == ClientRoom.client_id)
                    .where(ClientRoom.room_id == room_id, Client.type == "user")
                )
                or 0
            )

    def on_people_left(
        self, listener: Callable[[str, str, list[str]], Awaitable[None]]
    ) -> None:
        """Be told `(tenant_id, room_id, client_ids)` after people are taken
        out of a room, whether they left on their platform or were removed
        through Switch. For what a departure revokes on the server (a room
        admin's standing, say), which must not depend on any agent hearing
        about it. Only people: agents are removed through
        `remove_agents_from_room`."""
        self._people_left_listeners = (*self._people_left_listeners, listener)

    async def remove_users_from_room(
        self, room_id: str, user_names: list[str], *, removed_by: str
    ) -> list[RemovalMiss]:
        """Take people out of a room by name, at someone's request. Returns
        who did not go.

        In a room on a messaging app they are named as its platform names
        them, and go out of the platform channel first and then the room, so
        the two agree: a miss is a name nobody in the room goes by, or
        someone the platform would not remove from its channel (who stays in
        the room until they are removed there, when Switch hears of it and
        follows). In a room on none they are its workspace members, by
        Switch name or email (`ChatService.remove_people`).

        Names are matched among the room's own members, so a removal never
        has to ask the platform who someone is.
        """
        require_tenant_id()
        async with self._session_factory() as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            if room is None:
                raise ValueError(f"Room not found: {room_id}")
            members = await ExternalUserStore().get_by_room(session, room_id)
        if not room.bridge_id:
            return [
                RemovalMiss(name=name, reason="not_in_room")
                for name in await self.chats.remove_people(
                    room.tenant_id,
                    room.id,
                    user_names=user_names,
                    removed_by=removed_by,
                )
            ]
        if not room.external_channel_id:
            raise ValueError(f"Room {room_id} has no channel on its messaging app")
        by_name = {
            name: member.external_user_id
            for name, member in _members_by_name(room, members).items()
        }
        misses: list[RemovalMiss] = []
        # Every name asked for, by the account it names: two names can name
        # one person (`alice` and `U123`), and a refusal is reported under each.
        names_of: dict[str, list[str]] = {}
        for name in dict.fromkeys(user_names):
            external_user_id = by_name.get(name.lstrip("@").lower())
            if external_user_id is None:
                misses.append(RemovalMiss(name=name, reason="not_in_room"))
            else:
                names_of.setdefault(external_user_id, []).append(name)
        refused = await self.remove_people_from_room(
            room_id,
            list(names_of),
            removed_by=removed_by,
            removed_by_kind="user",
            from_channel=True,
        )
        misses.extend(
            RemovalMiss(name=name, reason="platform_refused")
            for external_user_id in refused
            for name in names_of.get(external_user_id, [external_user_id])
        )
        return misses

    async def remove_people_from_room(
        self,
        room_id: str,
        external_user_ids: list[str],
        *,
        removed_by: str | None = None,
        removed_by_kind: Literal["user", "platform"] = "platform",
        from_channel: bool = False,
    ) -> list[str]:
        """Take people out of a bridged room, by their account on its bridge.

        `removed_by` is who asked, written into the room's history with each
        departure; None when they left on their own. `from_channel` takes
        them out of the platform channel first, for a removal asked for in
        Switch rather than one the platform reported (where they are gone
        already). Then the room follows the channel: someone the platform
        would not remove (every one on Telegram; anyone in Slack's #general
        or a standard Teams channel, whose members are its team's) stays in
        the room too, since the channel is where membership lives and a room
        that disagreed with it would be put back by the next sync.

        Returns the ids the platform would not remove, who are therefore
        still in the room. Someone Switch never saw in the room is nothing to
        remove, and is not an error.
        """
        require_tenant_id()
        async with self._session_factory() as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            if room is None:
                raise ValueError(f"Room not found: {room_id}")
        if not room.bridge_id or not room.external_channel_id:
            raise ValueError(f"Room {room_id} is not bridged")
        if not external_user_ids:
            return []

        refused: list[str] = []
        if from_channel:
            collaboration_core = self._collab_lifecycle.get(room.bridge_id)
            if collaboration_core is None:
                raise ValueError(
                    "The room's messaging app isn't connected right now, so "
                    "nobody can be removed. Try again shortly."
                )
            # The platform reports each removal back as a leave, which can
            # arrive before this call takes them out of the room itself:
            # whichever removes the row writes the departure, so the bridge
            # is told who asked, to name them either way.
            collaboration_core.expect_removals(
                room.external_channel_id, external_user_ids, removed_by
            )
            try:
                refused = await collaboration_core.adapter.remove_users_from_channel(
                    room.external_channel_id, external_user_ids
                )
            except RuntimeError as e:
                collaboration_core.forget_expected_removals(
                    room.external_channel_id, external_user_ids
                )
                raise ValueError(
                    "The room's messaging app isn't connected right now, so "
                    "nobody can be removed. Try again shortly."
                ) from e
            collaboration_core.forget_expected_removals(
                room.external_channel_id, refused
            )
            external_user_ids = [i for i in external_user_ids if i not in refused]

        removed: list[str] = []
        with tenant_scope(room.tenant_id):
            async with tenant_session(self._session_factory, room.tenant_id) as session:
                targets: list[tuple[str, str]] = []
                for external_user_id in dict.fromkeys(external_user_ids):
                    person = await ExternalUserStore().get_by_external_id(
                        session, room.bridge_id, external_user_id
                    )
                    if person is None:
                        continue
                    client = await session.get(Client, person.client_id)
                    if client is not None:
                        targets.append((client.id, client.transport_user_id))
            for client_id, transport_user_id in targets:
                # Only a call that removed the membership counts: the same
                # departure is often reported more than once (a socket per
                # bot, two Slack events, a team's channels), and the rest
                # have nothing to undo.
                if (
                    await self._provisioning.kick_user(
                        room.transport_room_id, transport_user_id, removed_by=removed_by
                    )
                    is not False
                ):
                    removed.append(client_id)

        if removed:
            logger.info("Removed %d people from room %s", len(removed), room_id)
            self.room_changed(room.tenant_id, room.id)
            for listener in self._people_left_listeners:
                try:
                    await listener(room.tenant_id, room.id, removed)
                except Exception:
                    logger.exception(
                        "A people-left listener failed for room %s", room_id
                    )
            emit_safely(
                self._telemetry,
                "room_users_removed",
                {
                    "user_count": len(removed),
                    "removed_by_kind": removed_by_kind,
                },
            )
        return refused

    async def link_bridge_to_room(
        self,
        room_id: str,
        bridge_id: str,
        channel_type: ChannelType,
        external_channel_id: str | None = None,
        *,
        acting_user_id: str | None,
        acting_is_operator: bool,
    ) -> None:
        require_tenant_id()
        async with self._session_factory() as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            if room is None:
                raise ValueError(f"Room not found: {room_id}")

        with tenant_scope(room.tenant_id):
            await self._require_tenant_bridge(bridge_id)
            collaboration_core = self._collab_lifecycle.get(bridge_id)
            if collaboration_core is None:
                raise ValueError(f"Bridge not running: {bridge_id}")

            created_channel_name: str | None = None
            channel_setup_note: str | None = None
            creator: ExternalUser | None = None
            if external_channel_id is None:
                await self._require_channel_creation(bridge_id)
                created, creator = await self._create_channel(
                    collaboration_core,
                    bridge_id,
                    room.name,
                    room.description,
                    channel_type,
                    owner_user_id=room.owner_id,
                )
                external_channel_id = created.id
                created_channel_name = created.name
                channel_setup_note = created.setup_note
            else:
                await self._check_existing_channel(
                    collaboration_core,
                    bridge_id,
                    external_channel_id,
                    acting_user_id=acting_user_id,
                    acting_is_operator=acting_is_operator,
                    except_room_id=room_id,
                )
                channel_type = await collaboration_core.adapter.get_channel_type(
                    external_channel_id
                )

            async with tenant_session(self._session_factory, room.tenant_id) as session:
                try:
                    await self._room_store.update_bridge(
                        session,
                        room_id,
                        bridge_id=bridge_id,
                        channel_type=channel_type,
                        external_channel_id=external_channel_id,
                    )
                    await self._keep_private_channel_private(
                        session, room, channel_type
                    )
                    if created_channel_name is not None:
                        await self._room_store.set_created_channel_name(
                            session, room_id, created_channel_name
                        )
                    await session.commit()
                except IntegrityError as error:
                    raise self._channel_in_use(error, external_channel_id) from error

            collaboration_core.add_room_mapping(
                room.id, room.transport_room_id, external_channel_id, room.tenant_id
            )
            self._collab_lifecycle.rooms_changed(bridge_id)
            await _announce_connection(collaboration_core, external_channel_id, room.id)
            await self._ensure_channel_capture(
                collaboration_core, external_channel_id, channel_type
            )
            # Only a private channel the owner cannot get into is an error:
            # a public one they can still join themselves.
            if (
                await self._add_creator_to_channel(
                    collaboration_core,
                    room.id,
                    room.transport_room_id,
                    external_channel_id,
                    creator,
                    channel_type,
                )
                and channel_type == "channel_private"
            ):
                raise self._creator_left_out(collaboration_core)
            if channel_setup_note is not None:
                await self._tell_channel_setup(room, channel_setup_note)

        logger.info("Linked bridge %s to room %s", bridge_id, room_id)

    async def unbridge_buddy_chats(
        self, session: AsyncSession, account: ExternalUser, owner_id: str
    ) -> list[tuple[str, str]]:
        """Unbridge, in `session`, each room that is `owner_id`'s chat with
        their switch-buddy, reached from the chat account `account`, as that
        account stops leading to them: the chat is no longer theirs, and
        nothing more of the room reaches it. Only on a platform whose direct
        chats with the app are buddy chats (`direct_chats_are_buddy_chats`);
        the room stays, as a room of Switch alone.

        The rooms and their transport ids, for `buddy_chats_unbridged` once
        `session` has committed."""
        bridge = _in_bound_tenant(
            await self._collab_bridge_store.get(session, account.bridge_id)
        )
        if bridge is None:
            raise ValueError(f"Bridge not found: {account.bridge_id}")
        # A platform switched off here carries none of its chats; once it is
        # back on, a chat's next message lets its room go.
        adapter = self._collab_lifecycle.adapter_class(bridge.type)
        if adapter is None or not adapter.direct_chats_are_buddy_chats:
            return []
        rooms = await self._room_store.direct_rooms_reached_from(
            session,
            bridge_id=account.bridge_id,
            client_id=account.client_id,
            owner_id=owner_id,
        )
        for room in rooms:
            await self._room_store.clear_bridge(session, room.id)
        return [(room.id, room.transport_room_id) for room in rooms]

    def buddy_chats_unbridged(
        self, bridge_id: str, rooms: list[tuple[str, str]]
    ) -> None:
        """Stop carrying the rooms `unbridge_buddy_chats` unbridged, here and
        in every other process, once that has committed."""
        if not rooms:
            return
        collaboration_core = self._collab_lifecycle.get(bridge_id)
        if collaboration_core:
            for room_id, transport_room_id in rooms:
                collaboration_core.remove_room_mapping(room_id, transport_room_id)
        self._collab_lifecycle.rooms_changed(bridge_id)
        logger.info(
            "Unlinked bridge %s from buddy chat rooms %s: their owner unlinked "
            "the chat account",
            bridge_id,
            ", ".join(room_id for room_id, _ in rooms),
        )

    async def unlink_bridge_from_room(self, room_id: str) -> None:
        require_tenant_id()
        async with self._session_factory() as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            if room is None:
                raise ValueError(f"Room not found: {room_id}")

            bridge_id = room.bridge_id

        async with tenant_session(self._session_factory, room.tenant_id) as session:
            await self._room_store.clear_bridge(session, room_id)
            await session.commit()

        if bridge_id:
            collaboration_core = self._collab_lifecycle.get(bridge_id)
            if collaboration_core:
                collaboration_core.remove_room_mapping(room.id, room.transport_room_id)
            self._collab_lifecycle.rooms_changed(bridge_id)

        logger.info("Unlinked bridge from room %s", room_id)

    async def retire_bundled_mattermost_bridges(self) -> None:
        """Turn each room on a retiring bundled Mattermost connector into a
        plain Switch Console room, then mark the connector inactive.

        Switch no longer ships its own Mattermost, so the rooms on the one it
        seeded can only be read in Switch Console. A Mattermost server a user
        connected themselves is not preconfigured and is left alone. Only a
        person whose Mattermost account on that connector is linked to their
        Switch user is put in a room: an unlinked account says nothing about
        who may read it. A room that fails is logged and leaves the connector
        retiring, so the next boot tries again; a room already moved is no
        longer on the connector.
        """
        for tenant_id in await all_tenant_ids(self._session_factory):
            async with tenant_session(self._session_factory, tenant_id) as session:
                bridge_ids = list(
                    (
                        await session.execute(
                            select(CollaborationBridge.id).where(
                                CollaborationBridge.tenant_id == tenant_id,
                                CollaborationBridge.type == "mattermost",
                                CollaborationBridge.status == "retiring",
                                CollaborationBridge.preconfigured.is_(True),
                            )
                        )
                    ).scalars()
                )
            for bridge_id in bridge_ids:
                await self._retire_bridge(tenant_id, bridge_id)

    async def _retire_bridge(self, tenant_id: str, bridge_id: str) -> None:
        async with tenant_session(self._session_factory, tenant_id) as session:
            rooms = list(
                (
                    await session.execute(
                        select(Room).where(Room.bridge_id == bridge_id)
                    )
                ).scalars()
            )
        failed = 0
        for room in rooms:
            try:
                await self._retire_room(tenant_id, bridge_id, room)
            except Exception:
                failed += 1
                logger.warning(
                    "Could not move room %s off retired bundled Mattermost "
                    "connector %s; the next boot tries again",
                    room.id,
                    bridge_id,
                    exc_info=True,
                )
        if failed:
            logger.warning(
                "Bundled Mattermost connector %s stays retiring: %d of %d room(s) "
                "could not be moved",
                bridge_id,
                failed,
                len(rooms),
            )
            return
        async with tenant_session(self._session_factory, tenant_id) as session:
            await self._collab_bridge_store.update_status(
                session, bridge_id, "inactive"
            )
            await session.commit()
        logger.info(
            "Retired bundled Mattermost connector %s: %d room(s) moved to Switch "
            "Console",
            bridge_id,
            len(rooms),
        )

    async def _retire_room(self, tenant_id: str, bridge_id: str, room: Room) -> None:
        # Claims are self-service and record no admin approval, so an account
        # claimed by several people links none of them. Removing a member
        # keeps their claims, so only current members' claims count.
        sole_claims = (
            select(ExternalUserClaim.external_user_id)
            .join(
                TenantMember,
                (TenantMember.user_id == ExternalUserClaim.user_id)
                & (TenantMember.tenant_id == tenant_id),
            )
            .group_by(ExternalUserClaim.external_user_id)
            .having(func.count() == 1)
        )
        async with tenant_session(self._session_factory, tenant_id) as session:
            linked = list(
                (
                    await session.execute(
                        select(ExternalUserClaim.user_id, ExternalUser.external_user_id)
                        .join(
                            ExternalUser,
                            ExternalUser.id == ExternalUserClaim.external_user_id,
                        )
                        .join(
                            ClientRoom, ClientRoom.client_id == ExternalUser.client_id
                        )
                        .join(
                            TenantMember,
                            (TenantMember.user_id == ExternalUserClaim.user_id)
                            & (TenantMember.tenant_id == tenant_id),
                        )
                        .where(
                            ExternalUser.tenant_id == tenant_id,
                            ExternalUser.bridge_id == bridge_id,
                            ClientRoom.room_id == room.id,
                            ExternalUserClaim.external_user_id.in_(sole_claims),
                        )
                        .distinct()
                    )
                ).tuples()
            )
        owners = [i for i in dict.fromkeys((room.owner_id, room.created_by)) if i]
        await self._join_people(
            tenant_id,
            room.id,
            [],
            [*(user_id for user_id, _ in linked), *owners],
            announce=False,
        )
        for user_id, external_user_id in linked:
            logger.warning(
                "Retired Mattermost room %s: joined user %s on their unreviewed "
                "claim of external user %s",
                room.id,
                user_id,
                external_user_id,
            )
        async with tenant_session(self._session_factory, tenant_id) as session:
            row = await session.get(Room, room.id)
            assert row is not None
            if not await self.chats.members(session, row):
                logger.warning(
                    "Retired Mattermost room %s (%s) has no Switch Console member",
                    row.id,
                    row.name,
                )
            row.metadata_ = {
                **(row.metadata_ or {}),
                "retired_bridge": {
                    "type": "mattermost",
                    "bridge_id": bridge_id,
                    "external_channel_id": row.external_channel_id,
                },
            }
            row.bridge_id = None
            row.external_channel_id = None
            await session.commit()

    async def unlink_bridge_channel(
        self, bridge_id: str, external_channel_id: str
    ) -> None:
        """Detach the one room a bridge holds for an external channel.

        For a bridge that serves many installs and loses one: the rest of its
        rooms stay bridged, and this one becomes internal-only, as every room
        does when a whole bridge goes. A channel with no room — never
        provisioned, or already deleted — has nothing to detach.

        Reads under the tenant bound by the caller, like the rest of this
        service's unscoped sessions.
        """
        require_tenant_id()
        async with self._session_factory() as session:
            room = _in_bound_tenant(
                await self._room_store.get_by_external_channel(
                    session, bridge_id, external_channel_id
                )
            )
        if room is None:
            logger.info(
                "Bridge %s holds no room for channel %s; nothing to detach",
                bridge_id,
                external_channel_id,
            )
            return
        await self.unlink_bridge_from_room(room.id)

    async def change_bridge(
        self,
        room_id: str,
        *,
        bridge_id: str,
        channel_type: ChannelType | None = None,
        external_channel_id: str | None = None,
        acting_user_id: str | None,
        acting_is_operator: bool,
    ) -> None:
        """Move a room onto a different collaboration bridge.

        Provisions a fresh external channel on the target bridge and re-adds
        the room's current agents to it, then joins the target bridge's
        client so events route to the new channel.

        Pass ``external_channel_id`` to bind to an **existing** channel on the
        target bridge instead of provisioning a new one — e.g. to move a room
        back onto a channel it previously used (channels are left in place on
        bridge change, so the old one still exists). The caller is responsible
        for the id being a real channel on that bridge whose bridge bot is a
        member, and the bridge refuses one that is not its own to bind
        (`require_bindable_channel`); agents are still (re-)added to it. A
        private channel is bound only for the operator or a member of it
        (``acting_user_id``, ``acting_is_operator``: the person the move is
        for).
        The channel's type is then the platform's, whatever ``channel_type``
        says, and a room bound to one that is not public is made private in
        the same write, so the move shows its messages to nobody new.

        Human users are **not** carried over. A user's identity is
        bridge-specific (a Mattermost account is not the same as a Slack
        account), so there is no reliable cross-bridge mapping — they must be
        re-invited to the new channel manually. A warning is logged saying so.
        The one exception is the room's owner, put in a new channel through
        their confirmed account on the target bridge. For a private channel
        that is required, or nobody could get in, so the move is refused when
        they have none; a public one is made without them in that case.

        The old bridge is detached as soon as the room is bound to the new
        one: its in-memory room mapping is removed (so it stops syncing) and
        its client is kicked from the room.
        The old external channel itself is **left in place** on its platform —
        the adapter has no teardown primitive — so it lingers as an orphan that
        is no longer synced. A warning is logged disclosing this; archive or
        delete it manually on the old platform if you care.

        Also serves to bridge a previously internal-only room (``bridge_id``
        was None): the teardown step is simply skipped.
        """
        require_tenant_id()
        async with self._session_factory() as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            if room is None:
                raise ValueError(f"Room not found: {room_id}")
            agent_ids = await self._room_store.get_agent_ids(session, room_id)

        old_bridge_id = room.bridge_id
        old_external_channel_id = room.external_channel_id
        transport_room_id = room.transport_room_id

        if old_bridge_id == bridge_id:
            raise ValueError(f"Room {room_id} is already bound to bridge {bridge_id}")

        # One binding for everything from here on: the bridge check, the
        # channel provisioning/checks, the bridge-column update, and the
        # invite/kick below all act on this room's tenant.
        with tenant_scope(room.tenant_id):
            await self._require_tenant_bridge(bridge_id)
            new_bridge = self._collab_lifecycle.get(bridge_id)
            if new_bridge is None:
                raise ValueError(f"Bridge not running: {bridge_id}")

            # Keep the room's existing privacy when not told otherwise. A room that
            # never had a channel type gets a channel as visible as the room.
            resolved_channel_type: ChannelType = (
                channel_type  # type: ignore[assignment]
                or room.channel_type
                or (
                    "channel_public"
                    if room.read_visibility == "public"
                    else "channel_private"
                )
            )

            created_channel_name: str | None = None
            channel_setup_note: str | None = None
            creator: ExternalUser | None = None
            creator_left_out = False
            if external_channel_id is None:
                await self._require_channel_creation(bridge_id)
                created, creator = await self._create_channel(
                    new_bridge,
                    bridge_id,
                    room.name,
                    room.description,
                    resolved_channel_type,
                    owner_user_id=room.owner_id,
                )
                external_channel_id = created.id
                created_channel_name = created.name
                channel_setup_note = created.setup_note
            else:
                await self._check_existing_channel(
                    new_bridge,
                    bridge_id,
                    external_channel_id,
                    acting_user_id=acting_user_id,
                    acting_is_operator=acting_is_operator,
                    except_room_id=room_id,
                )
                resolved_channel_type = await new_bridge.adapter.get_channel_type(
                    external_channel_id
                )

            old_bridge = (
                self._collab_lifecycle.get(old_bridge_id) if old_bridge_id else None
            )
            # Guard the new channel until its mapping is registered, so the
            # bot's auto-join does not spawn a duplicate room (CHOO-1660).
            new_bridge.begin_provisioning(external_channel_id)
            try:
                async with self._session_factory() as session:
                    # The commit too: the store writes at once today, but a
                    # race lost at commit is the same conflict.
                    try:
                        await self._room_store.update_bridge(
                            session,
                            room_id,
                            bridge_id=bridge_id,
                            channel_type=resolved_channel_type,
                            external_channel_id=external_channel_id,
                        )
                        await self._keep_private_channel_private(
                            session,
                            room,
                            resolved_channel_type,
                        )
                        if created_channel_name is not None:
                            await self._room_store.set_created_channel_name(
                                session, room_id, created_channel_name
                            )
                        await session.commit()
                    except IntegrityError as error:
                        raise self._channel_in_use(
                            error, external_channel_id
                        ) from error

                new_bridge.add_room_mapping(
                    room_id, transport_room_id, external_channel_id, room.tenant_id
                )
                self._collab_lifecycle.rooms_changed(bridge_id)
                # The old bridge lets go in the same step, with nothing awaited
                # between: moved onto the same channel through another app of
                # it, both apps get each post, and a room mapped by both for
                # the length of the calls below would take every post twice.
                if old_bridge_id:
                    self._collab_lifecycle.rooms_changed(old_bridge_id)
                if old_bridge is not None:
                    old_bridge.remove_room_mapping(room_id, transport_room_id)
            finally:
                new_bridge.end_provisioning(external_channel_id)
            if old_bridge is not None:
                await self._provisioning.kick_user(
                    transport_room_id,
                    old_bridge._workspace_consumer_transport_user_id,
                )

            await _announce_connection(new_bridge, external_channel_id, room_id)
            await self._ensure_channel_capture(
                new_bridge, external_channel_id, resolved_channel_type
            )
            await self._provisioning.invite_to_room(
                transport_room_id, new_bridge._workspace_consumer_transport_user_id
            )

            # Onto the very channel it had, through another app of it
            # (`take_over_room`): the same people and the same channel, which
            # the caller carries over and nobody has to clean up.
            same_channel = external_channel_id == old_external_channel_id
            if resolved_channel_type not in ("direct", "group"):
                agent_names = await self._resolve_ids_to_names(agent_ids)
                await new_bridge.adapter.add_agents_to_channel(
                    external_channel_id, agent_names
                )
                # The one person who is carried over: the owner of a new
                # channel. A private one they could not get into otherwise is
                # reported at the end, once everything else is done. A public
                # one they can still join themselves.
                left_out = await self._add_creator_to_channel(
                    new_bridge,
                    room_id,
                    transport_room_id,
                    external_channel_id,
                    creator,
                    resolved_channel_type,
                )
                creator_left_out = (
                    bool(left_out) and resolved_channel_type == "channel_private"
                )
                if not same_channel:
                    logger.warning(
                        "Room %s moved to bridge %s: re-added %d agent(s) to "
                        "channel %s, but human users were NOT carried over "
                        "(identities are bridge-specific) — re-invite them to the "
                        "new channel manually.",
                        room_id,
                        bridge_id,
                        len(agent_names),
                        external_channel_id,
                    )

            if old_bridge_id and not same_channel:
                logger.warning(
                    "Room %s moved from bridge %s to %s; old external channel %s "
                    "left in place on its platform (no adapter teardown) and is "
                    "no longer synced — archive or delete it manually if "
                    "desired.",
                    room_id,
                    old_bridge_id,
                    bridge_id,
                    old_external_channel_id,
                )

        logger.info(
            "Changed bridge for room %s: %s -> %s (new channel %s)",
            room_id,
            old_bridge_id,
            bridge_id,
            external_channel_id,
        )
        if channel_setup_note is not None:
            await self._tell_channel_setup(room, channel_setup_note)
        if creator_left_out:
            raise self._creator_left_out(new_bridge)

    async def room_for_channel_elsewhere(
        self, bridge_id: str, external_channel_id: str
    ) -> Room | None:
        """The room another connection of the same platform channel holds for
        `external_channel_id`, which `bridge_id` sees under the same id: two
        Slack apps in one Enterprise org, say (`PlatformAdapter.channel_scope`).
        The oldest when there are several. None when no other bridge of the
        bound tenant shares this one's channel ids or none has a room for it.
        """
        tenant_id = require_tenant_id()
        await self._require_tenant_bridge(bridge_id)
        bridge = self._collab_lifecycle.get(bridge_id)
        if bridge is None:
            return None
        scope = bridge.adapter.channel_scope()
        if not scope:
            return None
        found: list[Room] = []
        async with tenant_session(self._session_factory, tenant_id) as session:
            for candidate in await self._room_store.get_by_channel_elsewhere(
                session, bridge_id, external_channel_id
            ):
                room = _in_bound_tenant(candidate)
                if room is None:
                    continue
                assert room.bridge_id is not None
                other = _in_bound_tenant(
                    await self._collab_bridge_store.get(session, room.bridge_id)
                )
                if other is None or other.type != bridge.bridge_type:
                    continue
                running = self._collab_lifecycle.get(other.id)
                if (
                    running is not None
                    and getattr(running, "tenant_id", tenant_id) == tenant_id
                ):
                    other_scope = running.adapter.channel_scope()
                else:
                    try:
                        other_scope = type(bridge.adapter).configured_channel_scope(
                            other.connection_config or {}
                        )
                    except Exception:
                        logger.warning(
                            "Could not read where bridge %s's channels come from",
                            other.id,
                            exc_info=True,
                        )
                        continue
                if scope & other_scope:
                    found.append(room)
        if len(found) > 1:
            logger.warning(
                "Channel %s has rooms through %d other connections (%s); bridge %s "
                "takes the oldest, %s, and the rest stay where they are",
                external_channel_id,
                len(found),
                ", ".join(f"{room.id} on {room.bridge_id}" for room in found),
                bridge_id,
                found[0].id,
            )
        return found[0] if found else None

    async def take_over_room(self, room_id: str, *, bridge_id: str) -> TakenOver:
        """Move a room onto `bridge_id`, another connection of the very channel
        it is bound to, as when the app a channel's room runs through is
        replaced by another app of the same Slack org.

        It is `change_bridge` onto the same channel, and what makes that
        different from a move to another platform is that the channel, its
        people and its posts are the same ones: the bridge's record of which
        post is which message moves with it, so a reply to an old post still
        threads and an edit still lands; a channel told it is connected is
        not told again; and a room named after the channel through the old
        app takes the new app's name. Its people are carried by the caller,
        the new bridge, which knows how to bring a person in
        (`CollaborationCore._take_over_room`); the ones it is to carry are
        returned.

        Raises only while the room is still bound to its old connection.

        The private-channel check `change_bridge` makes is for binding a
        channel a room did not have. Here the room already holds this
        channel, so the move shows it to nobody who could not already read it.
        """
        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            if room is None:
                raise ValueError(f"Room not found: {room_id}")
            old_bridge_id, channel_id = room.bridge_id, room.external_channel_id
            if old_bridge_id is None or channel_id is None:
                raise ValueError(f"Room {room_id} is not bridged")
            old_bridge = _in_bound_tenant(
                await self._collab_bridge_store.get(session, old_bridge_id)
            )
            new_bridge = _in_bound_tenant(
                await self._collab_bridge_store.get(session, bridge_id)
            )
            if old_bridge is None or new_bridge is None:
                raise ValueError(
                    f"Room {room_id} cannot move from bridge {old_bridge_id} to "
                    f"{bridge_id}: one of them is not in the room's tenant"
                )
            people = [
                person
                for person in await ExternalUserStore().get_by_room(session, room_id)
                if person.bridge_id == old_bridge_id
            ]
            await ChannelConnectionNoticeStore().carry(
                session,
                from_bridge_id=old_bridge_id,
                to_bridge_id=bridge_id,
                external_channel_id=channel_id,
            )
            await session.commit()

        # Once the room is bound to the new bridge it has moved, whatever
        # fails after: its threads and name still follow, its people are
        # still carried, and the failure is reported rather than raised, so
        # nobody is told the room stayed where it was.
        complete = True
        try:
            await self.change_bridge(
                room_id,
                bridge_id=bridge_id,
                external_channel_id=channel_id,
                acting_user_id=None,
                acting_is_operator=True,
            )
        except Exception:
            if await self._bound_bridge(room_id) != bridge_id:
                raise
            logger.exception(
                "Room %s moved from %s to %s with its channel %s, but the move "
                "did not finish; carrying its threads and people anyway",
                room_id,
                old_bridge.display_name,
                new_bridge.display_name,
                channel_id,
            )
            complete = False

        threads, renamed = 0, False
        try:
            async with tenant_session(self._session_factory, room.tenant_id) as session:
                threads = await BridgeMessageMapStore().move_channel(
                    session,
                    from_bridge_id=old_bridge_id,
                    to_bridge_id=bridge_id,
                    external_channel_id=channel_id,
                )
                renamed = await self._room_store.follow_connection_name(
                    session,
                    room_id,
                    old_display_name=old_bridge.display_name,
                    new_display_name=new_bridge.display_name,
                )
                await session.commit()
        except Exception:
            logger.exception(
                "Room %s moved from %s to %s, but its message mappings and name "
                "did not follow: replies to posts from before the move start "
                "new threads",
                room_id,
                old_bridge.display_name,
                new_bridge.display_name,
            )
            complete = False
        if renamed:
            self.room_changed(room.tenant_id, room_id)
        logger.info(
            "Room %s moved from %s to %s with its channel %s: %d message mappings "
            "moved, %d people to carry%s",
            room_id,
            old_bridge.display_name,
            new_bridge.display_name,
            channel_id,
            threads,
            len(people),
            ", renamed after the new connection" if renamed else "",
        )
        return TakenOver(
            room_id=room_id,
            transport_room_id=room.transport_room_id,
            tenant_id=room.tenant_id,
            from_bridge_id=old_bridge_id,
            from_display_name=old_bridge.display_name,
            people=people,
            complete=complete,
        )

    async def _bound_bridge(self, room_id: str) -> str | None:
        """The bridge a room is bound to now, read afresh."""
        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            return room.bridge_id if room is not None else None

    async def let_go_of_people(self, room_id: str, *, bridge_id: str) -> int:
        """Take the accounts of `bridge_id`, a room's old connection, out of
        it once the room moved to another connection of the same channel and
        its people were brought in through that one (`take_over_room`).
        Written as no departure: nobody left, they are reached through another
        app. Returns how many were in the room.

        Read when called rather than from the people the move set out to
        carry, so an account the old connection added while it ran goes too."""
        tenant_id = require_tenant_id()
        async with tenant_session(self._session_factory, tenant_id) as session:
            room = _in_bound_tenant(await self._room_store.get(session, room_id))
            if room is None:
                raise ValueError(f"Room not found: {room_id}")
            if room.bridge_id == bridge_id:
                raise ValueError(
                    f"Room {room_id} is still bound to bridge {bridge_id}: its "
                    "people there are not the old connection's"
                )
            clients = [
                client
                for person in await ExternalUserStore().get_by_room(session, room_id)
                if person.bridge_id == bridge_id
                and _in_bound_tenant(person) is not None
                and (
                    client := _in_bound_tenant(
                        await session.get(Client, person.client_id)
                    )
                )
                is not None
            ]
        removed = 0
        with tenant_scope(room.tenant_id):
            for client in clients:
                if (
                    await self._provisioning.kick_user(
                        room.transport_room_id, client.transport_user_id, announce=False
                    )
                    is not False
                ):
                    removed += 1
        if removed:
            self.room_changed(room.tenant_id, room_id)
        return removed

    def _resolve_agent_clients(
        self, agent_ids: list[str], tenant_id: str
    ) -> dict[str, str]:
        """`{client_id: transport_user_id}` for `tenant_id`'s agents among `agent_ids`.

        The running registry holds every tenant's clients, so it is asked for
        the room's tenant: an agent id from another tenant is refused with the
        same error as an unknown one, rather than getting as far as the
        membership write and failing differently there.
        """
        result: dict[str, str] = {}
        for agent_id in agent_ids:
            client = self._client_lifecycle.get_tenant_agent(agent_id, tenant_id)
            if client is None:
                raise ValueError(f"No running client for agent: {agent_id}")
            result[client.client_id] = client.transport_user_id
        return result

    def _resolve_system_clients(self, tenant_id: str) -> dict[str, str]:
        """`{client_id: transport_user_id}` for `tenant_id`'s system clients.

        Per tenant, not per deployment. `clients` is scoped, so there is an
        admin client per tenant rather than one for everyone, and the running
        registry this reads holds all of them at once. Handing another
        tenant's to a room is caught by `client_rooms`' composite foreign key
        on `(tenant_id, client_id)` — as an exception, not as a wrong row —
        so it is the room's own tenant that has to be asked for here.
        """
        result: dict[str, str] = {}
        for client_type in SYSTEM_CLIENT_TYPES:
            for client in self._client_lifecycle.get_by_type(client_type, tenant_id):
                result[client.client_id] = client.transport_user_id
        return result

    async def _invite_clients(
        self, transport_room_id: str, client_ids: dict[str, str]
    ) -> None:
        """Invites all clients to the room; each client auto-accepts."""
        for transport_user_id in client_ids.values():
            await self._provisioning.invite_to_room(
                transport_room_id, transport_user_id
            )

    async def reconcile_room_clients(self) -> None:
        """Ensure every room's clients are actually in it.

        Two sources of drift. Rooms created before a system-client type existed
        (e.g. the admin client) have no membership for it. And a membership
        change writes the `room_agents` row, invites, then records
        `room_clients` — so a crash in that window leaves a member the invite
        may never have reached, with the absent `room_clients` row as the
        marker.

        Run once at startup. The clients are starting concurrently, so agent
        clients are resolved from the database rather than from the running
        registry; a pending invite is accepted on the client's first sync.
        Idempotent: `invite_to_room` is a no-op for an already-joined user, and
        DB membership is only recorded where it is missing.

        Every tenant's rooms in one pass, and one room's failure is contained
        to that room. This runs inline in `main.run()` before the server is
        listening, so an exception escaping here is not a failed
        reconciliation — it is a deployment that does not start, for every
        tenant, because of one room belonging to one of them. The failures are
        counted and reported at `error`, so a contained one is still an
        operator's problem rather than a silent one.

        The database is asked only for the rooms missing a client, one query
        per tenant, and only those are read and written to. This runs under
        the boot lock, so every process that starts waits for it: reading
        every room, a deployment with tens of thousands of rooms took longer
        than the startup probe allows, and processes starting together were
        restarted while they waited. Archived rooms are left out: nothing is
        delivered in them, and one unarchived is repaired at the next start.
        """
        # Which tenants exist is the one read that spans them (the exemption,
        # `db/tenant_lookup.py`); each tenant's rooms are then an ordinary
        # scoped read, and each room's own tenant is bound again around
        # repairing that one room.
        missing_by_room: list[tuple[Room, dict[str, str]]] = []
        for tenant_id in await all_tenant_ids(self._session_factory):
            system_clients = self._resolve_system_clients(tenant_id)
            async with tenant_session(self._session_factory, tenant_id) as session:
                incomplete = await self._room_store.rooms_missing_clients(
                    session, tenant_id, system_clients
                )
                if not incomplete:
                    continue
                # Filtered on the row's own tenant, not left to the policy: on an
                # owner connection no policy narrows this read, and the fan-out
                # would act on every tenant's rows once per tenant. See
                # `db/tenant_lookup.py`, "a fan-out ... filters what it reads back".
                # Read in batches too: one bind per id, and a tenant can have
                # more incomplete rooms than a statement takes binds.
                ids = list(incomplete)
                for start in range(0, len(ids), RECONCILE_BATCH_SIZE):
                    batch = [
                        room
                        for room in (
                            await self._room_store.get_many(
                                session, ids[start : start + RECONCILE_BATCH_SIZE]
                            )
                        ).values()
                        if room.tenant_id == tenant_id
                    ]
                    room_ids = [room.id for room in batch]
                    existing = await self._room_store.client_ids_by_room(
                        session, room_ids
                    )
                    agents = await self._room_store.member_agent_clients_by_room(
                        session, room_ids
                    )
                    for room in batch:
                        missing = _missing_clients(
                            existing.get(room.id, []),
                            {**agents.get(room.id, {}), **system_clients},
                        )
                        if missing:
                            missing_by_room.append((room, missing))

        failures: list[str] = []
        for room, missing in missing_by_room:
            try:
                await self._add_missing_clients(room, missing)
            except Exception:
                logger.exception("Failed to reconcile clients into room %s", room.id)
                failures.append(room.id)
        if failures:
            logger.error(
                "Could not reconcile clients into %d of %d room(s): %s. Those "
                "rooms are missing system or agent clients until this is fixed "
                "and the service restarted.",
                len(failures),
                len(missing_by_room),
                ", ".join(failures),
            )

    async def reconcile_room(self, room: Room, external_user_ids: list[str]) -> None:
        """Put the room's agent and system clients in it where they are missing.

        For a caller repairing one room whose creation may have stopped after
        the room row committed and before its clients joined. A room on a
        bridge also gets the bridge client and the actors of
        `external_user_ids` (account ids on that bridge), ahead of the agents
        as in `create_room`.
        """
        with tenant_scope(room.tenant_id):
            if room.bridge_id is not None and room.external_channel_id is not None:
                collaboration_core = self._collab_lifecycle.get(room.bridge_id)
                if collaboration_core is None:
                    raise ValueError(f"Bridge not running: {room.bridge_id}")
                await self._provisioning.invite_to_room(
                    room.transport_room_id,
                    collaboration_core._workspace_consumer_transport_user_id,
                )
                await collaboration_core.ensure_external_users_in_room(
                    room.id, room.transport_room_id, external_user_ids
                )
            await self._reconcile_one_room(room)

    async def _reconcile_one_room(self, room: Room) -> None:
        with tenant_scope(room.tenant_id):
            async with self._session_factory() as session:
                existing = await self._room_store.get_client_ids(session, room.id)
                agents = await self._room_store.get_member_agent_clients(
                    session, room.id
                )
        # Resolved per room rather than once for the fan-out: the system
        # clients belong to a tenant, and which ones are this room's depends
        # on the room.
        missing = _missing_clients(
            existing, {**agents, **self._resolve_system_clients(room.tenant_id)}
        )
        if missing:
            await self._add_missing_clients(room, missing)

    async def _add_missing_clients(self, room: Room, missing: dict[str, str]) -> None:
        """Invite `missing` (`{client_id: transport_user_id}`) into the room and
        record their memberships, as the room's own tenant."""
        with tenant_scope(room.tenant_id):
            await self._invite_clients(room.transport_room_id, missing)
            async with self._session_factory() as session:
                for client_id in missing:
                    await self._room_store.add_client(session, client_id, room.id)
                await session.commit()
        logger.info("Reconciled %d client(s) into room %s", len(missing), room.id)

    async def resolve_bridge_users(
        self, bridge_id: str, names: list[str]
    ) -> dict[str, str]:
        """Which of ``names`` are people on the bridge, as name to external id.

        The same resolution room creation applies to a template's ``users:``
        (known users first, then an exact directory match), exposed so a
        ``user``-typed template param can be checked before the room exists.
        Raises when the bridge is not running, since nothing can be looked up
        on it then.
        """
        await self._require_tenant_bridge(bridge_id)
        collaboration_core = self._collab_lifecycle.get(bridge_id)
        if collaboration_core is None:
            raise ValueError("the room's messaging app is not running")
        return await collaboration_core.resolve_external_user_id_map(names)

    async def ensure_client_in_room(
        self, room_id: str, client_id: str, *, quiet: bool = False
    ) -> None:
        """Invite a single running client to the room (it auto-joins) and record
        its membership. Idempotent — safe to call repeatedly, e.g. on every
        bridged message from an external user's human actor."""
        room = await self._load_room(room_id)
        client = self._client_lifecycle.get(client_id)
        if client is None or getattr(client, "tenant_id", None) != room.tenant_id:
            raise ValueError(f"No running client: {client_id}")

        async with tenant_session(self._session_factory, room.tenant_id) as session:
            already_member = client_id in await self._room_store.get_client_ids(
                session, room_id
            )

        # The invite itself writes a membership row and an arrival message
        # scoped to this room's tenant (PostgresProvisioning.invite_to_room),
        # so it is bound here alongside the membership record below rather
        # than left to whatever tenant happened to already be ambient.
        with tenant_scope(room.tenant_id):
            if quiet:
                await self._provisioning.invite_to_room(
                    room.transport_room_id, client.transport_user_id, quiet=True
                )
            else:
                await self._provisioning.invite_to_room(
                    room.transport_room_id, client.transport_user_id
                )

            if not already_member:
                async with self._session_factory() as session:
                    await self._room_store.add_client(session, client_id, room_id)
                    await session.commit()


def _missing_clients(
    existing: Collection[str], expected: dict[str, str]
) -> dict[str, str]:
    """The entries of `expected` (`{client_id: transport_user_id}`) whose
    client is not among the room's `existing` client ids."""
    present = set(existing)
    return {cid: uid for cid, uid in expected.items() if cid not in present}


def _members_by_name(
    room: Room, members: list[ExternalUser]
) -> dict[str, ExternalUser]:
    """The room's platform members on its own bridge, by lowercased name and
    by platform id, which is how a mention a platform escaped (Slack's
    `<@U123>`) arrives. The first one wins a name two share."""
    by_name: dict[str, ExternalUser] = {}
    for member in members:
        if member.bridge_id == room.bridge_id:
            by_name.setdefault(member.external_username.lower(), member)
            by_name.setdefault(member.external_user_id.lower(), member)
    return by_name


async def names_the_owner(
    session: AsyncSession, room: Room, user_names: list[str]
) -> bool:
    """Whether any of `user_names`, matched as `remove_users_from_room`
    matches them, is the room's owner: a platform account they have claimed,
    or in a room on no messaging app, the owner by Switch name or email.
    Removing them takes the owner tier (`remove_owner`)."""
    if room.owner_id is None:
        return False
    if not room.bridge_id:
        owner = await session.get(User, room.owner_id)
        return owner is not None and any(
            name.strip().removeprefix("@").casefold()
            in (owner.name.casefold(), owner.email.casefold())
            for name in user_names
        )
    members = _members_by_name(
        room, await ExternalUserStore().get_by_room(session, room.id)
    )
    named = [
        members[n.lstrip("@").lower()]
        for n in user_names
        if n.lstrip("@").lower() in members
    ]
    if not named:
        return False
    claims = await ExternalUserStore().claims_for(session, [m.id for m in named])
    return any(
        claim.user_id == room.owner_id
        for member in named
        for claim in claims.get(member.id, [])
    )

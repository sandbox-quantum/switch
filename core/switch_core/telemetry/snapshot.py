"""Room activation, which the daily pass derives from what was said
(`reporter.py`), the milestones a deployment had passed before they existed,
and the shared normalisers telemetry values go through.

There is no usage snapshot or period count any more: Amplitude counts people,
rooms, agents and workspaces itself, from the person and the keyed ids each
event carries.

Read per tenant, because row-level security requires it: a session with
nothing bound reads nothing from a scoped table.

Room activation is derived here rather than detected at write time, which
would need a per-room flag and three extra queries on the hottest path to learn
something nobody needs within a day.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    CompoundSelect,
    Select,
    and_,
    exists,
    func,
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from switch_core import messaging_platforms
from switch_core.chats import CHAT_OPERATION_ID_KEY, MEMBER_CLIENT_TYPE
from switch_core.clients.admin_messages import (
    ADMIN_MARKER,
    AUTO_REPLY_FLAG,
    PLATFORM_MARKER,
    SAID_FOR_AGENT_FLAG,
    SENDER_IS_APP_MARKER,
)
from switch_core.db.models import (
    Agent,
    Client,
    ClientRoom,
    CollaborationBridge,
    Message,
    Room,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.tenant_lookup import all_tenant_ids
from switch_core.telemetry.catalogue import KNOWN_RUNTIMES
from switch_core.telemetry.deployment import CONNECTOR_ADDED_PREFIX, claims_named
from switch_core.telemetry.excluded import ExcludedWorkspaces

logger = logging.getLogger(__name__)

# `clients.type` for a human on a messaging platform: one human actor per
# external user per bridge.
HUMAN_CLIENT_TYPE = "user"
AGENT_CLIENT_TYPE = "agent"

# Who counts as a person: for a room becoming active, and whether a removed
# room was ever used. A person on a messaging platform, or in Switch Console
# through their `member` client.
PERSON_CLIENT_TYPES = (HUMAN_CLIENT_TYPE, MEMBER_CLIENT_TYPE)


# What a participant said, as opposed to everything else the transport stores in
# the same table: arrivals, tool and LLM call reports, task transitions. A
# command typed on a platform is something a person said.
SPOKEN_EVENT_TYPES = ("m.room.message", "com.switch.command")

# What Switch writes itself, whoever it is posted as: the auto-reply and
# everything else it says under an agent's name (`SAID_FOR_AGENT_FLAG`), its
# admin notices, and the platform's own messages (a template's kickoff, a
# scheduled message, a run notice). None is anything a participant said, and
# `message_sent` counts none of them.
SWITCH_WRITTEN_MARKERS = (
    AUTO_REPLY_FLAG,
    SAID_FOR_AGENT_FLAG,
    ADMIN_MARKER,
    PLATFORM_MARKER,
)


@dataclass(frozen=True)
class NewlyActiveRoom:
    """A room that became active in the window just read. See `newly_active_rooms`."""

    room_id: str
    # The milestone is measured from this, not from when the pass ran: a pass
    # is up to a whole interval late, always in the same direction.
    first_active_at: datetime
    seconds_since_room_created: float
    bridge_platform: str
    channel_type: str
    agent_count: int
    created_by_kind: str
    console_chat: bool


def _rooms_with_an_agent(tenant_id: str) -> CompoundSelect:
    """Room ids with an agent in them now, or that an agent has posted in.

    Uncorrelated, and matched with `IN` rather than as an `OR` of two
    `EXISTS`, so Postgres plans it as one semi-join: hashed across the tenant
    for the snapshot, or narrowed to the single room `room_had_human_activity`
    asks about. An `OR` of correlated probes cannot be planned that way and
    re-runs both for every human message, which on a large room with no agent
    is quadratic — and that check runs on every room archive and delete.

    Aliased so neither arm correlates with the human's `Client` and `Message`
    in the enclosing query.
    """
    member = aliased(Client)
    poster = aliased(Client)
    agent_message = aliased(Message)
    return union_all(
        select(ClientRoom.room_id)
        .join(member, member.id == ClientRoom.client_id)
        .where(
            ClientRoom.tenant_id == tenant_id,
            member.type == AGENT_CLIENT_TYPE,
            member.tenant_id == tenant_id,
        ),
        select(agent_message.room_id)
        .join(poster, poster.id == agent_message.sender_client_id)
        .where(
            agent_message.tenant_id == tenant_id,
            agent_message.seq > 0,
            poster.type == AGENT_CLIENT_TYPE,
            poster.tenant_id == tenant_id,
        ),
    )


def _human_activity_conditions(
    tenant_id: str, person_types: tuple[str, ...]
) -> tuple[Any, ...]:
    """A person said something in a room with an agent: less integrations
    (`_room_activity_conditions`), what makes a room active. Assumes the
    caller has already joined `Client` on `Message.sender_client_id`.

    Both conditions are kept:

    - **The room must have an agent in it, or have had one post in it.** A
      message from a bridge relay or the admin client is not a person, and a
      person talking in a room with no agent is not using the product this
      telemetry is about — two agents talking to each other is likewise not
      activity, which is why this keys on the human side only. Membership
      alone would make the lifetime questions depend on who is in the room at
      the moment they are asked: a busy room whose agents were removed before
      it was archived would read as never used. An agent's messages outlive
      its membership, so they answer for the room's history.
    - **`seq` must be positive.** `MessageStore.create_historical` backfills
      imported history with a negative `seq`, and a backfill is not someone
      using the product today. Nothing calls it yet, so this half is a latent
      guard rather than a live one — but it costs nothing to apply everywhere
      a message is read as activity, and every count in this module that
      already reads live traffic (`collect_tenant_counts`'s message and turn
      counts) applies the identical filter, so leaving it off here would be
      the inconsistent choice.
    """
    return (
        *_human_message_conditions(tenant_id, person_types),
        Message.room_id.in_(_rooms_with_an_agent(tenant_id)),
    )


def _room_activity_conditions(
    tenant_id: str, person_types: tuple[str, ...]
) -> tuple[Any, ...]:
    """The one definition of "a person used this room", shared by every path
    that asks it: the once-per-room activation event, the first-room-active
    evidence, and the "was this room ever active" check on deletion and
    archival. Who counts as a person is the caller's `person_types`.

    `_human_activity_conditions`, less a post the bridge marked as an
    integration's (`SENDER_IS_APP_MARKER`): an alerting app posting into a
    room with an agent is not anyone using it. By post rather than by
    identity: an integration's posts relayed before its bridge marked them
    carry no mark, and are read as a person's.
    """
    return (
        *_human_activity_conditions(tenant_id, person_types),
        ~Message.content.has_key(SENDER_IS_APP_MARKER),
    )


def _spoken() -> tuple[Any, ...]:
    """Something a participant said, not a row the transport stored beside it.

    Every durable event is a row in `messages`, so without this an agent
    joining a room or reporting a tool call reads as an agent message, and a
    person being added to a room reads as that person being active. What
    Switch writes itself is excluded too (`SWITCH_WRITTEN_MARKERS`), even
    under an agent's name: an agent that greeted a room it was added to and
    was never run has said nothing.
    """
    return (
        Message.event_type.in_(SPOKEN_EVENT_TYPES),
        *(~Message.content.has_key(marker) for marker in SWITCH_WRITTEN_MARKERS),
    )


def _human_message_conditions(
    tenant_id: str, person_types: tuple[str, ...]
) -> tuple[Any, ...]:
    """The message half of `_human_activity_conditions`: a person said it, and
    it is live traffic rather than a backfill."""
    return (
        Client.type.in_(person_types),
        Client.tenant_id == tenant_id,
        Message.seq > 0,
        *_spoken(),
    )


async def room_had_human_activity(
    session: AsyncSession, tenant_id: str, room_id: str
) -> bool:
    """Whether this room has ever seen a person use it. See
    `_room_activity_conditions`.

    The session must already be bound to `tenant_id`; the predicate is named
    anyway, for the reason `collect_tenant_counts` gives.

    The agent condition is asked of the one room rather than of each message.
    Uncorrelated, Postgres evaluates it once before reading anything, so a
    room with no agent is answered without scanning its history — this runs
    on every archive and delete.
    """
    agent_rooms = _rooms_with_an_agent(tenant_id).subquery()
    found = await session.execute(
        select(Message.id)
        .join(Client, Client.id == Message.sender_client_id)
        .where(
            Message.tenant_id == tenant_id,
            Message.room_id == room_id,
            *_human_message_conditions(tenant_id, PERSON_CLIENT_TYPES),
            ~Message.content.has_key(SENDER_IS_APP_MARKER),
            exists(
                select(agent_rooms.c.room_id).where(agent_rooms.c.room_id == room_id)
            ),
        )
        .limit(1)
    )
    return found.scalar_one_or_none() is not None


async def counted_tenant_ids(
    session_factory: async_sessionmaker[AsyncSession],
    excluded: ExcludedWorkspaces | None,
) -> list[str]:
    """Every tenant the counts are made over: all of them but the workspaces
    left out of telemetry (`telemetry/excluded.py`). One whose name could not
    be read is counted, as its events are sent."""
    tenant_ids = list(await all_tenant_ids(session_factory))
    if excluded is None or not excluded.on:
        return tenant_ids
    counted: list[str] = []
    for tenant_id in tenant_ids:
        try:
            if await excluded.excluded(tenant_id):
                continue
        except Exception:
            logger.warning(
                "Usage counts: could not tell whether tenant %s is left out of "
                "telemetry; it is counted.",
                tenant_id,
                exc_info=True,
            )
        counted.append(tenant_id)
    return counted


async def milestones_passed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    activated_before: datetime | None,
) -> set[str]:
    """The milestones the database shows this deployment has passed, for
    `deployment.settle_from_evidence`.

    `activated_before` limits the room-activity evidence to rooms that went
    live before it (`_RoomActivation`): a room that went live later is the
    next snapshot pass's to report, and settling it here would lose it.

    - `first_room_created`: a room a person made exists.
    - `first_room_active`: a person used one of those rooms with an agent in
      it (`_room_activity_conditions`).
    - `first_agent_session`: the same, as `SUPERSEDED_MILESTONES` reads it: a
      person using a room with an agent means sessions have run.
    - `first_agent_registered`: an agent exists.
    - `first_agent_connected`: an agent has said something, which it can do
      only once it has been online.
    - `first_connector_added`: a connector a person added (not the setup
      step's own) has connected, as its first-connect claim records.

    Evidence of what is still there, so a deployment whose only room was
    deleted claims no `first_room_created`, and reports it, late, at its next.
    Raises if any tenant cannot be read: settling from part of the evidence
    would report the rest as firsts that are not.
    """
    passed: set[str] = set()
    connected = set(await claims_named(session_factory, CONNECTOR_ADDED_PREFIX))
    kind = Room.metadata_["created_by_kind"].astext
    by_a_person = (kind == "user") | kind.is_(None)
    for tenant_id in await all_tenant_ids(session_factory):
        async with tenant_session(session_factory, tenant_id) as session:
            activation = _RoomActivation.of(tenant_id)
            checks: dict[str, Select[Any]] = {
                "first_room_created": select(Room.id).where(
                    Room.tenant_id == tenant_id, by_a_person
                ),
                "first_room_active": select(Room.id)
                .join(
                    activation.first_interaction,
                    activation.first_interaction.c.room_id == Room.id,
                )
                .outerjoin(
                    activation.agent_joined,
                    activation.agent_joined.c.room_id == Room.id,
                )
                .outerjoin(
                    activation.agent_posted,
                    activation.agent_posted.c.room_id == Room.id,
                )
                .where(
                    Room.tenant_id == tenant_id,
                    by_a_person,
                    activation.agent_since.is_not(None),
                    *(
                        (activation.activated_at < activated_before,)
                        if activated_before is not None
                        else ()
                    ),
                ),
                "first_agent_registered": select(Agent.id).where(
                    Agent.tenant_id == tenant_id
                ),
                "first_agent_connected": select(Message.id)
                .join(Client, Client.id == Message.sender_client_id)
                .where(
                    Message.tenant_id == tenant_id,
                    Client.tenant_id == tenant_id,
                    Client.type == AGENT_CLIENT_TYPE,
                    *_spoken(),
                ),
                "first_connector_added": select(CollaborationBridge.id).where(
                    CollaborationBridge.tenant_id == tenant_id,
                    CollaborationBridge.preconfigured.is_(False),
                    CollaborationBridge.id.in_(connected),
                ),
            }
            for milestone, query in checks.items():
                if milestone in passed:
                    continue
                if await session.scalar(select(exists(query))):
                    passed.add(milestone)
    if "first_room_active" in passed:
        passed.add("first_agent_session")
    return passed


@dataclass(frozen=True)
class _RoomActivation:
    """When each room of a tenant went live: the later of its first
    interaction by a person (`_room_activity_conditions`) and the first sign
    of an agent in it (the first current agent member to join, or the first
    agent message, whichever came first). The one definition the snapshot's
    `newly_active_rooms` and the evidence settlement share, so a room the
    settlement leaves alone is one the snapshot will report.

    A query joins `first_interaction` to `Room`, outer-joins the other two,
    and keeps rows where `agent_since` is not null.
    """

    first_interaction: Any
    agent_joined: Any
    agent_posted: Any
    agent_since: Any
    activated_at: Any

    @classmethod
    def of(cls, tenant_id: str) -> _RoomActivation:
        first_interaction = (
            select(
                Message.room_id.label("room_id"),
                func.min(Message.sent_at).label("first_at"),
            )
            .join(Client, Client.id == Message.sender_client_id)
            .where(
                Message.tenant_id == tenant_id,
                *_room_activity_conditions(tenant_id, PERSON_CLIENT_TYPES),
            )
            .group_by(Message.room_id)
            .subquery()
        )
        agent_joined = (
            select(
                ClientRoom.room_id.label("room_id"),
                func.min(ClientRoom.joined_at).label("at"),
            )
            .join(Client, Client.id == ClientRoom.client_id)
            .where(
                ClientRoom.tenant_id == tenant_id,
                Client.type == AGENT_CLIENT_TYPE,
                Client.tenant_id == tenant_id,
            )
            .group_by(ClientRoom.room_id)
            .subquery()
        )
        agent_posted = (
            select(
                Message.room_id.label("room_id"),
                func.min(Message.sent_at).label("at"),
            )
            .join(Client, Client.id == Message.sender_client_id)
            .where(
                Message.tenant_id == tenant_id,
                Message.seq > 0,
                Client.type == AGENT_CLIENT_TYPE,
                Client.tenant_id == tenant_id,
            )
            .group_by(Message.room_id)
            .subquery()
        )
        # LEAST and GREATEST skip NULLs, so a room with no agent at all would
        # otherwise become active at its first human message.
        agent_since = func.least(agent_joined.c.at, agent_posted.c.at)
        return cls(
            first_interaction=first_interaction,
            agent_joined=agent_joined,
            agent_posted=agent_posted,
            agent_since=agent_since,
            activated_at=func.greatest(first_interaction.c.first_at, agent_since),
        )


async def newly_active_rooms(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    since: datetime,
    now: datetime | None = None,
    excluded: ExcludedWorkspaces | None = None,
) -> list[NewlyActiveRoom]:
    """Rooms that became active after `since`.

    A room becomes active the moment it has both a human message and an agent:
    the later of its earliest human message and the earliest sign of an agent
    (the first agent to join among its current members, or the first agent
    message, whichever came first). Taking the later of the two is what lets a
    room where somebody spoke before any agent was added still be reported,
    once the agent arrives.

    The window is what makes this once-per-room without storing anything: a
    room qualifies only if it became active inside it, and each window starts
    where the last one ended. A room that was already active before `since` is
    skipped for good.

    The cost of that is a room can be reported late — up to one window — and
    cannot be reported at all if the deployment was down when the window that
    covered it would have run. Both are acceptable for a figure nobody reads
    inside a day. Two duplicates are possible. An agent that never posted,
    removed and added back, moves its room's join time later, and the room can
    be reported a second time. And a Slack room that only an integration had
    made active, which releases before integrations stopped counting reported,
    is reported again the first time a person speaks in it.

    One tenant's failure is contained to that tenant, the same as
    `collect_usage`: its rooms are collected into a scratch list first and only
    folded into the result if every query for it succeeds, so a query that
    raises partway through never contributes a partial set of rooms. The
    caller advances its watermark regardless, so a contained tenant's rooms
    for this window are never reported — logged as an error rather than
    crashing the pass.
    """
    moment = now or datetime.now(UTC)
    found: list[NewlyActiveRoom] = []
    tenant_ids = await counted_tenant_ids(session_factory, excluded)
    failed_tenants: list[str] = []

    for tenant_id in tenant_ids:
        tenant_found: list[NewlyActiveRoom] = []
        try:
            async with tenant_session(session_factory, tenant_id) as session:
                activation = _RoomActivation.of(tenant_id)
                activated_at = activation.activated_at
                agent_count = (
                    select(func.count())
                    .select_from(ClientRoom)
                    .join(Client, Client.id == ClientRoom.client_id)
                    .where(
                        ClientRoom.room_id == Room.id,
                        ClientRoom.tenant_id == tenant_id,
                        Client.type == AGENT_CLIENT_TYPE,
                        Client.tenant_id == tenant_id,
                    )
                    .scalar_subquery()
                )
                rows = await session.execute(
                    select(
                        Room.id,
                        Room.created_at,
                        activated_at,
                        Room.channel_type,
                        Room.bridge_id,
                        Room.metadata_["created_by_kind"].astext,
                        agent_count,
                        Room.metadata_.has_key(CHAT_OPERATION_ID_KEY),
                    )
                    .join(
                        activation.first_interaction,
                        activation.first_interaction.c.room_id == Room.id,
                    )
                    .outerjoin(
                        activation.agent_joined,
                        activation.agent_joined.c.room_id == Room.id,
                    )
                    .outerjoin(
                        activation.agent_posted,
                        activation.agent_posted.c.room_id == Room.id,
                    )
                    .where(
                        and_(
                            Room.tenant_id == tenant_id,
                            activation.agent_since.is_not(None),
                            activated_at > since,
                            activated_at <= moment,
                        )
                    )
                )

                platforms = await _bridge_platforms(session)
                for (
                    room_id,
                    created_at,
                    active_at,
                    channel_type,
                    bridge_id,
                    kind,
                    agents,
                    console_chat,
                ) in rows:
                    tenant_found.append(
                        NewlyActiveRoom(
                            room_id=room_id,
                            first_active_at=as_utc(active_at),
                            seconds_since_room_created=max(
                                (active_at - created_at).total_seconds(), 0.0
                            ),
                            bridge_platform=normalise_platform(
                                platforms.get(bridge_id)
                            ),
                            channel_type=normalise_channel_type(channel_type),
                            agent_count=int(agents or 0),
                            created_by_kind=normalise_actor_kind(kind),
                            console_chat=bool(console_chat),
                        )
                    )
        except Exception:
            logger.exception(
                "Usage snapshot: failed to collect newly-active rooms for tenant %s",
                tenant_id,
            )
            failed_tenants.append(tenant_id)
            continue
        found.extend(tenant_found)

    if failed_tenants:
        logger.error(
            "Usage snapshot: could not check %d of %d tenant(s) for "
            "newly-active rooms: %s. Any room of theirs that went active in "
            "this window will never be reported as room_became_active: the "
            "next window starts where this one ends.",
            len(failed_tenants),
            len(tenant_ids),
            ", ".join(failed_tenants),
        )
    return found


async def _bridge_platforms(session: AsyncSession) -> dict[str | None, str]:
    """Bridge id → platform, for the tenant this session is bound to."""
    rows = await session.execute(
        select(CollaborationBridge.id, CollaborationBridge.type)
    )
    return {bridge_id: platform for bridge_id, platform in rows.all()}


def as_utc(moment: datetime) -> datetime:
    """A timestamp column as an aware UTC datetime."""
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def normalise_actor_kind(kind: str | None) -> str:
    """A stamped `created_by_kind` as the catalogue spells it.

    Rooms predating the stamp carry nothing and read as `user`, the same
    conservative default the room counts use. Anything unrecognised reads as
    `system` rather than raising: an unknown origin is machinery, and a room
    creation must not fail because a later kind was added without touching
    this file.
    """
    if kind in ("user", "agent", "system"):
        return str(kind)
    return "user" if kind is None else "system"


def normalise_channel_type(channel_type: str | None) -> str:
    """A `rooms.channel_type` as the catalogue spells it.

    The column predates the catalogue and carries a value the closed set does
    not: `group`, the pre-rename name for a private channel (see the
    `rename channel types` migration). Mapped rather than passed through,
    because an unmapped value would raise at the point of emission and take a
    room creation down with it.
    """
    if channel_type in ("channel_public", "channel_private", "direct"):
        return str(channel_type)
    if channel_type == "group":
        return "channel_private"
    if channel_type == "channel":
        return "channel_public"
    return "none"


def normalise_platform(platform: str | None) -> str:
    """A bridge type as the catalogue spells it.

    `none` only where there is no bridge at all. A type this build has not
    registered — a connection whose adapter was since removed — is still a
    bridge on some platform, so it is `unknown` rather than a claim that the
    room has no bridge.
    """
    if not platform:
        return "none"
    if messaging_platforms.lookup(platform) is None:
        return "unknown"
    return platform


def normalise_template_kind(kind: str | None) -> str:
    """A template's kind as the catalogue spells it.

    The column is free text, so only the three the product uses are named and
    an operator's own kind reports as `other`.
    """
    return kind if kind in ("room", "group", "agent") else "other"


def normalise_known_agent_type(metadata: dict | None) -> str:
    """The runtime behind an agent, as the catalogue spells it."""
    if not metadata:
        return "none"
    declared = metadata.get("known_agent_type")
    if declared is None:
        return "none"
    if declared in KNOWN_RUNTIMES:
        return str(declared)
    return "other"

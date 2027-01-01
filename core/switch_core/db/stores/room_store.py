from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Text,
    and_,
    cast,
    delete,
    exists,
    literal,
    null,
    or_,
    select,
    true,
    union,
    update,
)
from sqlalchemy import func as sa_func
from sqlalchemy import tuple_ as sa_tuple
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from switch_core.authz import Principal, require_group_filing
from switch_core.chats import MEMBER_CLIENT_TYPE
from switch_core.db.audit import AuditAction, record_audit_event, request_actor
from switch_core.db.fingerprint import Fingerprint, row_hash
from switch_core.db.id_lists import any_of
from switch_core.db.models import (
    Agent,
    Client,
    ClientRoom,
    ExternalUser,
    ExternalUserClaim,
    Message,
    Room,
    RoomAdmin,
    RoomGroup,
    Skill,
    TenantMember,
    User,
    require_tenant_id,
    room_agents,
    room_user_skills,
)
from switch_core.db.stores.delivery_cursor_store import DeliveryCursorStore
from switch_core.decision.routing import RoomRouting, room_routing_in, routing_metadata
from switch_core.room_policy import PRIVATE_CHANNELS
from switch_core.skill_delivery import restart_agents_on_commit

# Where a room's name came from, in its `metadata`. Both "channel" and
# "created" follow the linked channel's renames:
# - "channel": a room the bridge adopted from a channel, named
#   "<messaging app>: <channel name>".
# - "created": a room named in Switch whose channel Switch made from that name;
#   it takes the channel's new name as the platform shows it.
# - "custom": a person or an agent named it; it keeps that name.
# Absent on rooms from before it was kept.
NAME_SOURCE_KEY = "name_source"
# The linked platform channel's name as the bridge last saw it.
LINKED_CHANNEL_NAME_KEY = "linked_channel_name"

# A room's routing mode (`!routing`) is its `routing` key, with the older
# switches it replaced read and written beside it (`decision/routing.py`).

# `!auto-route fallback @name`: the agent id that gets the messages auto-route
# could not decide because the decision service failed. Absent by default.
AUTO_ROUTE_FALLBACK_KEY = "auto_route_fallback_agent"
# When Switch last told the room auto-route is unavailable, so it says so at
# most once an hour however many processes and restarts there are.
DECISION_NOTICE_AT_KEY = "decision_notice_at"

#: How long after a room's row was written an addition to it by whoever made it
#: still counts as part of making it (`details.room_just_created` on
#: `AuditAction.ROOM_MEMBER_ADDED`). Making a room commits the row first and
#: then adds its agents and people in transactions of their own, some of them
#: after a messaging app has answered, so this is longer than any of that
#: takes. It is far shorter than the ten minutes a monitor counts additions
#: over, so a room made now and filled with other people ten minutes later
#: reads as additions to a room that already existed.
ROOM_CREATION_WINDOW_SECONDS = 120

#: The key in a detached room's metadata saying which bridge it was on and what
#: kind of channel it was there (`RoomStore.clear_bridge`).
DETACHED_FROM = "detached_from"

#: What the bridge puts between its name and the people in the description of a
#: direct room it adopts. Erasure reads it as the evidence that a room detached
#: before `DETACHED_FROM` was recorded was a direct chat.
DIRECT_ROOM_DESCRIPTION = " DM — "


def auto_route_fallback_in(metadata: dict | None) -> str | None:
    """The agent id a room's metadata names as its triage agent, if any."""
    value = (metadata or {}).get(AUTO_ROUTE_FALLBACK_KEY)
    return value if isinstance(value, str) else None


@dataclass(frozen=True)
class Membership:
    """A client's membership of one room, as `client_rooms` records it."""

    room_id: str
    transport_room_id: str
    joined_at: datetime


class AgentRoom(NamedTuple):
    """A room an agent is a member of, as its list of rooms names it."""

    room_id: str
    name: str
    archived: bool


class ChannelMapping(NamedTuple):
    """A bridged room as a bridge maps it to its channel."""

    room_id: str
    transport_room_id: str
    external_channel_id: str
    tenant_id: str


async def _sharing_on(session: AsyncSession, tenant_id: str) -> bool:
    from switch_core.db.stores.skill_store import SkillStore

    return await SkillStore().sharing_on(session)


class RoomStore:
    async def create(self, session: AsyncSession, room: Room) -> Room:
        session.add(room)
        await session.flush()
        return room

    async def get(self, session: AsyncSession, room_id: str) -> Room | None:
        return await session.get(Room, room_id)

    async def routing_choice(
        self, session: AsyncSession, room_id: str
    ) -> RoomRouting | None:
        """The room's own routing choice, None while it follows the defaults
        or when the room does not exist."""
        room = await session.get(Room, room_id)
        if room is None:
            return None
        return room_routing_in(room.metadata_)

    async def set_routing(
        self, session: AsyncSession, room_id: str, choice: RoomRouting | None
    ) -> None:
        """Set the room's own routing choice, or with None return it to the
        defaults. Raises ValueError for a room that does not exist."""
        room = await session.get(Room, room_id)
        if room is None:
            raise ValueError(f"Room {room_id} does not exist")
        metadata = dict(room.metadata_ or {})
        for key, value in routing_metadata(choice).items():
            if value is None:
                metadata.pop(key, None)
            else:
                metadata[key] = value
        room.metadata_ = metadata
        await session.flush()

    async def auto_route_fallback(
        self, session: AsyncSession, room_id: str
    ) -> str | None:
        """The agent id of the room's triage agent for auto-route, if any."""
        room = await session.get(Room, room_id)
        if room is None:
            return None
        return auto_route_fallback_in(room.metadata_)

    async def set_auto_route_fallback(
        self, session: AsyncSession, room_id: str, agent_id: str | None
    ) -> None:
        """Name the room's triage agent, or none with None. Raises ValueError
        for a room that does not exist."""
        await self._set_metadata_key(
            session, room_id, AUTO_ROUTE_FALLBACK_KEY, agent_id
        )

    async def claim_decision_notice(
        self, session: AsyncSession, room_id: str, *, every_seconds: int
    ) -> bool:
        """Record that the room is being told auto-route is unavailable, and
        say whether to tell it: False when it was told less than
        `every_seconds` ago. One statement on the database's clock, so two
        processes failing at once tell the room once."""
        stamped = await session.scalar(
            update(Room)
            .where(
                Room.id == room_id,
                or_(
                    Room.metadata_[DECISION_NOTICE_AT_KEY].astext.is_(None),
                    Room.metadata_[DECISION_NOTICE_AT_KEY].astext.cast(
                        DateTime(timezone=True)
                    )
                    < sa_func.now()
                    - sa_func.make_interval(0, 0, 0, 0, 0, 0, every_seconds),
                ),
            )
            .values(
                metadata_=sa_func.coalesce(
                    Room.metadata_, sa_func.jsonb_build_object()
                ).op("||")(
                    sa_func.jsonb_build_object(
                        DECISION_NOTICE_AT_KEY, cast(sa_func.now(), Text)
                    )
                )
            )
            .returning(Room.id)
            .execution_options(synchronize_session=False)
        )
        return stamped is not None

    async def _set_metadata_key(
        self, session: AsyncSession, room_id: str, key: str, value: object
    ) -> None:
        """Set one key in the room's metadata, or remove it when `value` is
        None, leaving every other key as it was."""
        room = await session.get(Room, room_id)
        if room is None:
            raise ValueError(f"Room {room_id} does not exist")
        metadata = dict(room.metadata_ or {})
        if value is None:
            metadata.pop(key, None)
        else:
            metadata[key] = value
        room.metadata_ = metadata
        await session.flush()

    async def get_with_membership(
        self, session: AsyncSession, room_id: str, agent_id: str
    ) -> tuple[Room, bool] | None:
        """The room plus whether `agent_id` is one of its members.

        `None` when no such room exists, which the caller must distinguish
        from a room the agent simply cannot see. Outer-joined so both answers
        come back in one statement — the pair is the single most frequent
        authorization question in the bridge.
        """
        result = await session.execute(
            select(Room, room_agents.c.agent_id)
            .outerjoin(
                room_agents,
                (Room.id == room_agents.c.room_id)
                & (room_agents.c.agent_id == agent_id),
            )
            .where(Room.id == room_id, Room.tenant_id == require_tenant_id())
        )
        row = result.one_or_none()
        if row is None:
            return None
        return row[0], row[1] is not None

    async def get_by_transport_room_id(
        self, session: AsyncSession, transport_room_id: str
    ) -> Room | None:
        """Resolve a room by its transport room id (`transport_room_id`) within the bound tenant.

        Scoped explicitly rather than left to row-level security:
        `matrix_room_id` is unique per tenant
        (`uq_rooms_tenant_matrix_room_id`), not globally, so the moment a
        second tenant has a room bound to the same transport id, an unfiltered
        read here matches both rows and raises `MultipleResultsFound` out of
        every inbound-event path that resolves a room this way (provisioning,
        the Postgres transport, admin commands). Every caller that reaches
        this by now already knows its tenant — `PostgresTransport` and the
        two `Actor` subclasses carry it on the row they were built from,
        and `PostgresProvisioning` is only ever called from `room_service`
        inside a `tenant_scope` bound to the room it is acting on — so there
        is no bootstrap case left that needs an unfiltered fallback, the same
        as `ClientStore.get_by_transport_user_id`.
        """
        result = await session.execute(
            select(Room).where(
                Room.tenant_id == require_tenant_id(),
                Room.transport_room_id == transport_room_id,
            )
        )
        return result.scalar_one_or_none()

    async def transport_ids_of_open_rooms(
        self, session: AsyncSession, tenant_id: str
    ) -> list[tuple[str, str]]:
        """The transport room id and the room id of every room of the tenant
        that is not archived, in one read (`transport.postgres.RoomIds`)."""
        result = await session.execute(
            select(Room.transport_room_id, Room.id).where(
                Room.tenant_id == tenant_id, Room.archived_at.is_(None)
            )
        )
        return [(transport_room_id, room_id) for transport_room_id, room_id in result]

    async def run_rooms(self, session: AsyncSession, root_id: str) -> list[Room]:
        """Every room of the run rooted at ``root_id``, the root first, then in
        the order they were created. Archived rooms are included: a run is a
        record of what happened."""
        result = await session.execute(
            select(Room)
            .where(
                Room.tenant_id == require_tenant_id(),
                or_(Room.id == root_id, Room.run_id == root_id),
            )
            .order_by(Room.run_id.is_not(None), Room.created_at)
        )
        return list(result.scalars().all())

    async def path_to_root(self, session: AsyncSession, room_id: str) -> list[Room]:
        """``room_id`` and each room above it, up to the root of its run.

        Parents are set when a room is created and never change, so the walk
        cannot loop; the bound is only there so a corrupted row cannot hang a
        request."""
        tenant_id = require_tenant_id()
        path: list[Room] = []
        current: str | None = room_id
        while current is not None and len(path) < 1000:
            room = await session.get(Room, current)
            if room is None or room.tenant_id != tenant_id:
                break
            path.append(room)
            current = room.parent_room_id
        return path

    async def set_run_control(
        self, session: AsyncSession, root_id: str, control: dict[str, object] | None
    ) -> None:
        await session.execute(
            update(Room)
            .where(Room.tenant_id == require_tenant_id(), Room.id == root_id)
            .values(run_control=control)
        )

    async def recent_run_roots(
        self, session: AsyncSession, *, user_id: str | None, limit: int
    ) -> list[str]:
        """The roots of the runs most recently added to, newest first.

        A run is a template a person ran or a room an agent created, with
        everything agents created below it. With ``user_id`` only the runs that
        user took part in count: a template they ran, or a room one of their
        agents created (``created_by`` is the agent's owner on that path).
        Without it, every run, which is what an admin sees."""
        root = sa_func.coalesce(Room.run_id, Room.id)
        in_run = or_(
            Room.run_id.is_not(None),
            Room.template_name.is_not(None),
            Room.created_by_agent_id.is_not(None),
        )
        stmt = select(root).where(Room.tenant_id == require_tenant_id(), in_run)
        if user_id is not None:
            stmt = stmt.where(
                Room.created_by == user_id,
                or_(
                    Room.created_by_agent_id.is_not(None),
                    Room.template_name.is_not(None),
                ),
            )
        stmt = stmt.group_by(root).order_by(sa_func.max(Room.created_at).desc())
        result = await session.execute(stmt.limit(limit))
        return [row[0] for row in result.all()]

    async def count(self, session: AsyncSession, shown: ColumnElement[bool]) -> int:
        """How many rooms the bound tenant has that are not archived and
        `shown` (`readable_by`) admits, as the rooms list shows them."""
        return (
            await session.scalar(
                select(sa_func.count())
                .select_from(Room)
                .where(
                    Room.tenant_id == require_tenant_id(),
                    Room.archived_at.is_(None),
                    shown,
                )
            )
        ) or 0

    async def get_all(
        self, session: AsyncSession, *, include_archived: bool = False
    ) -> list[Room]:
        stmt = select(Room)
        if not include_archived:
            stmt = stmt.where(Room.archived_at.is_(None))
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def page_all(
        self,
        session: AsyncSession,
        *,
        include_archived: bool,
        name_contains: str | None,
        limit: int,
        after: tuple[datetime, str] | None,
        reader: Principal,
        member_agent_id: str,
    ) -> list[Room]:
        """Up to `limit` rooms after the `(created_at, id)` position `after`,
        oldest first, whose name contains `name_contains` (any case).

        Only rooms an agent may see are returned: those its owner `reader`
        may read (as `list_readable`; every room for the operator) and
        those `member_agent_id` is in. An agent with no owner sees public
        rooms and its own."""
        stmt = select(Room).where(visible_to_agent(reader, agent_id=member_agent_id))
        if not include_archived:
            stmt = stmt.where(Room.archived_at.is_(None))
        if name_contains:
            stmt = stmt.where(Room.name.icontains(name_contains, autoescape=True))
        if after is not None:
            stmt = stmt.where(
                sa_tuple(Room.created_at, Room.id)
                > sa_tuple(literal(after[0]), literal(after[1]))
            )
        stmt = stmt.order_by(Room.created_at, Room.id).limit(limit)
        return list((await session.execute(stmt)).scalars().all())

    async def list_visible_to_agent(
        self,
        session: AsyncSession,
        *,
        reader: Principal,
        member_agent_id: str,
        include_archived: bool,
    ) -> list[Room]:
        """Every room an agent may see, as `page_all` filters them, unpaged."""
        stmt = select(Room).where(visible_to_agent(reader, agent_id=member_agent_id))
        if not include_archived:
            stmt = stmt.where(Room.archived_at.is_(None))
        return list((await session.execute(stmt)).scalars().all())

    async def list_readable(
        self,
        session: AsyncSession,
        reader: Principal,
        *,
        include_archived: bool = False,
    ) -> list[Room]:
        """Return rooms `reader` may read (`readable_by`). Archived rooms are
        excluded unless `include_archived`."""
        stmt = select(Room).where(readable_by(reader))
        if not include_archived:
            stmt = stmt.where(Room.archived_at.is_(None))
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def page_readable(
        self,
        session: AsyncSession,
        reader: Principal,
        *,
        include_archived: bool,
        search: str | None,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> list[Room]:
        """`list_readable`, oldest first, the ones whose name or description
        holds `search` (any case), past `after` (a room's creation and id):
        `limit` rooms and one more, so the caller knows whether a page
        follows."""
        stmt = select(Room).where(readable_by(reader))
        if not include_archived:
            stmt = stmt.where(Room.archived_at.is_(None))
        if search:
            needle = _like_needle(search)
            stmt = stmt.where(
                or_(
                    Room.name.ilike(needle, escape=_LIKE_ESCAPE),
                    Room.description.ilike(needle, escape=_LIKE_ESCAPE),
                )
            )
        if after is not None:
            stmt = stmt.where(
                sa_tuple(Room.created_at, Room.id)
                > sa_tuple(literal(after[0]), literal(after[1]))
            )
        stmt = stmt.order_by(Room.created_at, Room.id).limit(limit + 1)
        return list((await session.execute(stmt)).scalars().all())

    async def visible_room_ids(
        self,
        session: AsyncSession,
        room_ids: Collection[str],
        visible: ColumnElement[bool],
    ) -> set[str]:
        """Of `room_ids`, the rooms `visible` holds for."""
        if not room_ids:
            return set()
        result = await session.execute(
            select(Room.id).where(Room.id.in_(room_ids), visible)
        )
        return set(result.scalars().all())

    async def visible_names(
        self,
        session: AsyncSession,
        room_ids: Collection[str],
        visible: ColumnElement[bool],
    ) -> dict[str, str]:
        """Of `room_ids`, the names of the rooms `visible` holds for, keyed by
        room id."""
        if not room_ids:
            return {}
        result = await session.execute(
            select(Room.id, Room.name).where(any_of(Room.id, room_ids), visible)
        )
        return {room_id: name for room_id, name in result.tuples()}

    async def involved_room_ids(
        self, session: AsyncSession, user_id: str, room_ids: Collection[str]
    ) -> set[str]:
        """Of `room_ids`, the rooms `involves(user_id)` holds for."""
        if not room_ids:
            return set()
        result = await session.execute(
            select(Room.id).where(Room.id.in_(room_ids), involves(user_id))
        )
        return set(result.scalars().all())

    async def person_room_ids(
        self, session: AsyncSession, user_id: str, room_ids: Collection[str]
    ) -> set[str]:
        """Of `room_ids`, the rooms the user is in themselves (`is_in_person`)."""
        if not room_ids:
            return set()
        result = await session.execute(
            select(Room.id).where(Room.id.in_(room_ids), is_in_person(user_id))
        )
        return set(result.scalars().all())

    async def last_message_at(
        self, session: AsyncSession, room_ids: Collection[str]
    ) -> dict[str, datetime]:
        """When each of `room_ids` last had a message, from any platform; a
        room with none is left out. One newest-row lookup per room on
        `ix_messages_room_sent_at`, not a scan of its history."""
        if not room_ids:
            return {}
        newest = (
            select(Message.sent_at)
            .where(Message.room_id == Room.id, Message.event_type == "m.room.message")
            .order_by(Message.sent_at.desc())
            .limit(1)
            .correlate(Room)
            .scalar_subquery()
        )
        result = await session.execute(
            select(Room.id, newest).where(Room.id.in_(room_ids))
        )
        return {room_id: at for room_id, at in result.all() if at is not None}

    async def admin_room_ids(
        self, session: AsyncSession, user_id: str, room_ids: Collection[str]
    ) -> set[str]:
        """Of `room_ids`, the rooms `user_id` is a room admin of. Only while
        they take part in it: a grant left behind by someone who has gone
        counts for nothing."""
        if not room_ids:
            return set()
        result = await session.execute(
            select(Room.id).where(
                Room.id.in_(room_ids),
                involves(user_id),
                exists().where(
                    RoomAdmin.room_id == Room.id, RoomAdmin.user_id == user_id
                ),
                _still_a_member(user_id),
            )
        )
        return set(result.scalars().all())

    async def people_present(self, session: AsyncSession, room_id: str) -> set[str]:
        """The transport ids of the people present in the room: the platform
        accounts and Switch Console members with a membership row. Agents and
        Switch's own clients (the admin, the bridges) are not people."""
        result = await session.execute(
            select(Client.transport_user_id)
            .join(ClientRoom, ClientRoom.client_id == Client.id)
            .where(
                ClientRoom.room_id == room_id,
                or_(
                    Client.type == MEMBER_CLIENT_TYPE,
                    exists().where(ExternalUser.client_id == Client.id),
                ),
            )
        )
        return set(result.scalars().all())

    async def people_in_room(
        self, session: AsyncSession, room_id: str
    ) -> list[tuple[str, str]]:
        """(user id, name) of every workspace member who takes part in the
        room, by name: who could be made a room admin.

        The same four ways in as `involves`, read from the room's own rows
        rather than tested for every member of the workspace, so a large
        workspace costs no more than a small one."""
        ways_in = union(
            select(Room.owner_id.label("user_id")).where(Room.id == room_id),
            select(Client.user_id).where(
                ClientRoom.room_id == room_id,
                ClientRoom.client_id == Client.id,
                Client.type == MEMBER_CLIENT_TYPE,
            ),
            select(ExternalUserClaim.user_id).where(
                ClientRoom.room_id == room_id,
                ClientRoom.client_id == ExternalUser.client_id,
                ExternalUser.id == ExternalUserClaim.external_user_id,
            ),
            select(Agent.owner_id).where(
                room_agents.c.room_id == room_id,
                room_agents.c.agent_id == Agent.id,
            ),
        ).subquery()
        result = await session.execute(
            select(User.id, User.name)
            .join(ways_in, ways_in.c.user_id == User.id)
            .join(
                TenantMember,
                (TenantMember.user_id == User.id)
                & (TenantMember.tenant_id == require_tenant_id()),
            )
            .order_by(User.name, User.id)
        )
        return [(uid, name) for uid, name in result.tuples()]

    async def list_admins(self, session: AsyncSession, room_id: str) -> list[RoomAdmin]:
        """The room's room admins who still take part in it, longest-standing
        first."""
        result = await session.execute(
            select(RoomAdmin)
            .join(Room, Room.id == RoomAdmin.room_id)
            .where(
                RoomAdmin.room_id == room_id,
                involves(RoomAdmin.user_id),
                _still_a_member(RoomAdmin.user_id),
            )
            .order_by(RoomAdmin.granted_at, RoomAdmin.user_id)
        )
        return list(result.scalars().all())

    async def add_admin(
        self,
        session: AsyncSession,
        room_id: str,
        user_id: str,
        *,
        granted_by: str | None,
    ) -> bool:
        """Make `user_id` a room admin of `room_id`, and say whether this call
        did (False when they already were). Whether they may be one is the
        caller's to check (`room_admins.grant`)."""
        added = await session.scalar(
            pg_insert(RoomAdmin)
            .values(
                tenant_id=require_tenant_id(),
                room_id=room_id,
                user_id=user_id,
                granted_by=granted_by,
            )
            .on_conflict_do_nothing()
            .returning(RoomAdmin.user_id)
        )
        await session.flush()
        return added is not None

    async def remove_admin(
        self, session: AsyncSession, room_id: str, user_id: str
    ) -> bool:
        """Take `user_id` off `room_id`'s room admins, and say whether they
        were on it."""
        removed = await session.scalar(
            delete(RoomAdmin)
            .where(RoomAdmin.room_id == room_id, RoomAdmin.user_id == user_id)
            .returning(RoomAdmin.user_id)
        )
        await session.flush()
        return removed is not None

    async def prune_admins(self, session: AsyncSession, room_id: str) -> list[str]:
        """Drop the room admins of `room_id` who no longer take part in it,
        and return their user ids. Called when someone leaves the room, and
        before anyone joins it, so leaving takes the role with it rather than
        keeping it for a return. Reads (`admin_room_ids`, `list_admins`) also
        ignore a grant its holder has outlived, for the ways of leaving that
        happen elsewhere."""
        gone = (
            select(Room.id)
            .where(Room.id == room_id, involves(RoomAdmin.user_id))
            .exists()
        )
        result = await session.execute(
            delete(RoomAdmin)
            .where(RoomAdmin.room_id == room_id, ~gone)
            .returning(RoomAdmin.user_id)
        )
        removed = list(result.scalars().all())
        await session.flush()
        return removed

    async def delete(self, session: AsyncSession, room_id: str) -> None:
        await session.execute(delete(ClientRoom).where(ClientRoom.room_id == room_id))
        # Its agents lose its skills with it (both rows go by cascade).
        await self._resync_room_skills(
            session, room_id, await self.get_agent_ids(session, room_id)
        )
        room = await session.get(Room, room_id)
        if room:
            await session.delete(room)
        await session.flush()

    async def update_bridge(
        self,
        session: AsyncSession,
        room_id: str,
        *,
        bridge_id: str,
        channel_type: str,
        external_channel_id: str | None,
    ) -> None:
        room = await session.get(Room, room_id)
        if room is None:
            return
        room.bridge_id = bridge_id
        room.channel_type = channel_type
        room.external_channel_id = external_channel_id
        room.bridge_disconnected_at = None
        room.messages_purge_after = None
        await session.flush()

    async def correct_channel_type(
        self,
        session: AsyncSession,
        *,
        bridge_id: str,
        external_channel_id: str,
        channel_type: str,
    ) -> list[str]:
        """Set `channel_type` on this bridge's rooms bound to the channel and
        saved as a channel of the other privacy; returns the ids that changed."""
        result = await session.execute(
            update(Room)
            .where(
                Room.bridge_id == bridge_id,
                Room.external_channel_id == external_channel_id,
                Room.channel_type.in_(("channel_public", "channel_private")),
                Room.channel_type != channel_type,
            )
            .values(channel_type=channel_type)
            .returning(Room.id)
        )
        return list(result.scalars().all())

    async def direct_rooms_reached_from(
        self, session: AsyncSession, *, bridge_id: str, client_id: str, owner_id: str
    ) -> list[Room]:
        """The direct rooms on `bridge_id` that `owner_id` owns and the chat
        account whose client is `client_id` is in."""
        result = await session.execute(
            select(Room)
            .join(ClientRoom, ClientRoom.room_id == Room.id)
            .where(
                Room.bridge_id == bridge_id,
                Room.channel_type == "direct",
                Room.owner_id == owner_id,
                ClientRoom.client_id == client_id,
            )
        )
        return list(result.scalars())

    async def clear_bridge(
        self,
        session: AsyncSession,
        room_id: str,
        *,
        disconnected_at: datetime | None = None,
        purge_after: datetime | None = None,
    ) -> None:
        """Detach the room from its bridge. Which bridge, and what kind of
        channel it was there, stay in the room's metadata (`DETACHED_FROM`):
        nothing else would say afterwards that the room was a direct chat
        named after a person on that bridge, which erasing them needs."""
        room = await session.get(Room, room_id)
        if room is None:
            return
        if room.bridge_id is not None:
            room.metadata_ = {
                **(room.metadata_ or {}),
                DETACHED_FROM: {
                    "bridge_id": room.bridge_id,
                    "channel_type": room.channel_type,
                },
            }
        room.bridge_id = None
        room.channel_type = None
        room.external_channel_id = None
        if disconnected_at is not None:
            room.bridge_disconnected_at = disconnected_at
        if purge_after is not None:
            room.messages_purge_after = purge_after
        await session.flush()

    # How fresh `room_agents.last_connected_at` is kept: a reconnect within
    # this window writes nothing, so a busy agent doesn't write on every call.
    LAST_CONNECTED_GRANULARITY = timedelta(minutes=10)

    async def touch_agent_connected(
        self, session: AsyncSession, room_id: str, agent_id: str
    ) -> None:
        """Record that ``agent_id`` connected to ``room_id`` now
        (`room_agents.last_connected_at`), unless it already did within
        `LAST_CONNECTED_GRANULARITY`. What ranks an agent's rooms by recent
        use. A room the agent isn't in has no row, and nothing is written."""
        now = datetime.now(UTC)
        await session.execute(
            update(room_agents)
            .where(
                room_agents.c.tenant_id == require_tenant_id(),
                room_agents.c.room_id == room_id,
                room_agents.c.agent_id == agent_id,
                or_(
                    room_agents.c.last_connected_at.is_(None),
                    room_agents.c.last_connected_at
                    < now - self.LAST_CONNECTED_GRANULARITY,
                ),
            )
            .values(last_connected_at=now)
        )

    async def add_agents(
        self,
        session: AsyncSession,
        room_id: str,
        agent_ids: list[str],
        *,
        join_event_listeners: set[str] | None = None,
    ) -> list[str]:
        """Add agents to a room, returning the ones this call put in.

        `join_event_listeners` is the subset of `agent_ids` that should receive
        `room_join` and `room_leave` events in this room. Any agent not in that set keeps the
        column default (off) — agents are opted in to join events explicitly.
        An agent already in the room is left as it is, so two concurrent adds
        of the same agent both succeed, and only one of them returns it.
        """
        if not agent_ids:
            return []
        await self.prune_admins(session, room_id)
        listeners = join_event_listeners or set()
        added = await session.scalars(
            pg_insert(room_agents)
            .values(
                [
                    {
                        "room_id": room_id,
                        "agent_id": aid,
                        "receives_join_events": aid in listeners,
                    }
                    for aid in agent_ids
                ]
            )
            .on_conflict_do_nothing()
            .returning(room_agents.c.agent_id)
        )
        inserted = list(added)
        await session.flush()
        await self._resync_room_skills(session, room_id, inserted)
        return inserted

    async def _resync_room_skills(
        self, session: AsyncSession, room_id: str, agent_ids: list[str]
    ) -> None:
        """Agents that joined or left a room with skills get them, or lose
        them, at their device's next sync: their revisions are raised in this
        transaction and their devices told once it commits. Every way an agent
        joins or leaves a room comes through `add_agents` / `remove_agents`."""
        if not agent_ids:
            return
        tenant_id = require_tenant_id()
        has_skills = await session.execute(
            select(room_user_skills.c.skill_id)
            .where(
                room_user_skills.c.tenant_id == tenant_id,
                room_user_skills.c.room_id == room_id,
            )
            .limit(1)
        )
        if has_skills.first() is not None:
            await restart_agents_on_commit(session, tenant_id, agent_ids)

    async def drop_private_skills_of_absent_owners(
        self,
        session: AsyncSession,
        room_ids: Collection[str],
        *,
        only_skill_id: str | None = None,
        name: str | None = None,
    ) -> set[str]:
        """Take off `room_ids` each private skill whose owner no longer takes
        part in the room (`involves`): it reaches only its owner's agents, so
        it reaches nobody there, nobody else may see it, and it would still
        count toward the room's limit. Each room is told once, unnamed, when
        this commits; with `only_skill_id`, only that skill is looked at, and
        it is named `name` where one is given (a room that saw it added).
        Returns the rooms it came off."""
        if not room_ids:
            return set()
        tenant_id = require_tenant_id()
        orphaned = (
            await session.execute(
                select(room_user_skills.c.room_id, room_user_skills.c.skill_id)
                .join(
                    Skill,
                    (Skill.id == room_user_skills.c.skill_id)
                    & (Skill.tenant_id == room_user_skills.c.tenant_id),
                )
                .join(
                    Room,
                    (Room.id == room_user_skills.c.room_id)
                    & (Room.tenant_id == room_user_skills.c.tenant_id),
                )
                .where(
                    room_user_skills.c.tenant_id == tenant_id,
                    room_user_skills.c.room_id.in_(list(room_ids)),
                    Skill.read_visibility != "public",
                    ~involves(Skill.owner_id),
                    *(
                        [room_user_skills.c.skill_id == only_skill_id]
                        if only_skill_id is not None
                        else []
                    ),
                )
            )
        ).all()
        if only_skill_id is not None and name is not None:
            return await self._drop_room_skills(
                session,
                tenant_id,
                [(room_id, skill_id, name) for room_id, skill_id in orphaned],
            )
        return await self._drop_room_skills(
            session,
            tenant_id,
            [(room_id, skill_id, None) for room_id, skill_id in orphaned],
        )

    async def drop_room_skills_of_owner(
        self, session: AsyncSession, owner_id: str
    ) -> set[str]:
        """Take every skill of `owner_id`'s off every room of this workspace,
        for someone leaving it: their skills stop being shared, so none
        reaches anyone there any more. Called before they stop being shared:
        a room is told the name of each shared one, and once, unnamed, of
        private ones."""
        tenant_id = require_tenant_id()
        rows = (
            await session.execute(
                select(
                    room_user_skills.c.room_id,
                    room_user_skills.c.skill_id,
                    Skill.read_visibility,
                    Skill.title,
                    Skill.slug,
                )
                .join(
                    Skill,
                    (Skill.id == room_user_skills.c.skill_id)
                    & (Skill.tenant_id == room_user_skills.c.tenant_id),
                )
                .where(
                    room_user_skills.c.tenant_id == tenant_id,
                    Skill.owner_id == owner_id,
                )
            )
        ).all()
        sharing_on = await _sharing_on(session, tenant_id)
        return await self._drop_room_skills(
            session,
            tenant_id,
            [
                (
                    room_id,
                    skill_id,
                    (title or slug) if visibility == "public" and sharing_on else None,
                )
                for room_id, skill_id, visibility, title, slug in rows
            ],
        )

    async def _drop_room_skills(
        self,
        session: AsyncSession,
        tenant_id: str,
        removals: Sequence[tuple[str, str, str | None]],
    ) -> set[str]:
        """Delete (room, skill) attachments; each removal carries the title
        to name it by, or None to say only that a private skill went (once
        per room)."""
        from switch_core.room_skill_notices import (
            PRIVATE_SKILL_REMOVED,
            shared_skill_removed_notice,
            tell_rooms_on_commit,
        )

        if not removals:
            return set()
        for room_id, skill_id, _title in removals:
            await session.execute(
                delete(room_user_skills).where(
                    room_user_skills.c.tenant_id == tenant_id,
                    room_user_skills.c.room_id == room_id,
                    room_user_skills.c.skill_id == skill_id,
                )
            )
        room_ids = {room_id for room_id, _, _ in removals}
        rooms = {
            room.id: room
            for room in (
                await session.execute(
                    select(Room).where(
                        Room.tenant_id == tenant_id, Room.id.in_(room_ids)
                    )
                )
            )
            .scalars()
            .all()
        }
        affected: set[str] = set()
        for room_id in sorted(room_ids):
            room = rooms.get(room_id)
            if room is not None and room.archived_at is None:
                titles = sorted(
                    title for rid, _, title in removals if rid == room_id and title
                )
                for title in titles:
                    tell_rooms_on_commit(
                        session, [room], shared_skill_removed_notice(title)
                    )
                if any(rid == room_id and title is None for rid, _, title in removals):
                    tell_rooms_on_commit(session, [room], PRIVATE_SKILL_REMOVED)
            affected.update(await self.get_agent_ids(session, room_id))
        # Any agents still in those rooms lose what came off at their next sync.
        await restart_agents_on_commit(session, tenant_id, sorted(affected))
        return room_ids

    async def set_receives_join_events(
        self, session: AsyncSession, room_id: str, agent_id: str, value: bool
    ) -> None:
        """Toggle whether `agent_id` receives `room_join` and `room_leave` events in `room_id`.

        Raises ValueError if the agent is not a member of the room.
        """
        result = await session.execute(
            update(room_agents)
            .where(
                room_agents.c.room_id == room_id,
                room_agents.c.agent_id == agent_id,
            )
            .values(receives_join_events=value)
        )
        if not result.rowcount:  # type: ignore[attr-defined]
            raise ValueError(f"Agent {agent_id} is not a member of room {room_id}")
        await session.flush()

    async def get_receives_join_events(
        self, session: AsyncSession, room_id: str, agent_id: str
    ) -> bool:
        """Whether `agent_id` is configured to receive `room_join` and `room_leave` events in
        `room_id`. Returns False if the agent is not a member."""
        result = await session.execute(
            select(room_agents.c.receives_join_events).where(
                room_agents.c.room_id == room_id,
                room_agents.c.agent_id == agent_id,
            )
        )
        return bool(result.scalar_one_or_none())

    async def get_join_event_listeners(
        self, session: AsyncSession, room_id: str
    ) -> list[str]:
        """Agent ids in `room_id` configured to receive `room_join` and `room_leave` events."""
        result = await session.execute(
            select(room_agents.c.agent_id).where(
                room_agents.c.room_id == room_id,
                room_agents.c.receives_join_events.is_(True),
            )
        )
        return list(result.scalars().all())

    async def remove_agents(
        self, session: AsyncSession, room_id: str, agent_ids: list[str]
    ) -> int:
        """Take agents out of a room. Returns how many were in it."""
        if not agent_ids:
            return 0
        result = await session.execute(
            delete(room_agents)
            .where(
                room_agents.c.room_id == room_id,
                room_agents.c.agent_id.in_(agent_ids),
            )
            .returning(room_agents.c.agent_id)
        )
        removed_ids = list(result.scalars().all())
        # An agent that leaves stops being the room's One agent, as its alias
        # goes with its membership row; the room follows the defaults again.
        room = await session.get(Room, room_id)
        own = room_routing_in(room.metadata_) if room is not None else None
        if own is not None and own.agent_id in agent_ids:
            await self.set_routing(session, room_id, None)
        await session.flush()
        # Someone who took part only through an agent has left with it.
        await self.prune_admins(session, room_id)
        await self._resync_room_skills(session, room_id, removed_ids)
        if removed_ids:
            await self.drop_private_skills_of_absent_owners(session, [room_id])
        return len(removed_ids)

    async def get_rooms_for_agent(
        self, session: AsyncSession, agent_id: str, *, include_archived: bool = False
    ) -> list[Room]:
        stmt = (
            select(Room)
            .join(room_agents, Room.id == room_agents.c.room_id)
            .where(room_agents.c.agent_id == agent_id)
        )
        if not include_archived:
            stmt = stmt.where(Room.archived_at.is_(None))
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def room_ids_by_agent(
        self, session: AsyncSession, agent_ids: Collection[str]
    ) -> dict[str, set[str]]:
        """The ids of every room each agent is a member of, archived rooms
        included, in one query: what `get_rooms_for_agent(include_archived=True)`
        gives one agent at a time. Every agent asked about has a key."""
        by_agent: dict[str, set[str]] = {agent_id: set() for agent_id in agent_ids}
        if not by_agent:
            return by_agent
        result = await session.execute(
            select(room_agents.c.agent_id, room_agents.c.room_id)
            .join(Room, Room.id == room_agents.c.room_id)
            .where(room_agents.c.agent_id.in_(by_agent))
        )
        for agent_id, room_id in result.all():
            by_agent[agent_id].add(room_id)
        return by_agent

    async def rooms_of_agents(
        self,
        session: AsyncSession,
        agent_ids: Collection[str],
        visible: ColumnElement[bool],
    ) -> dict[str, list[AgentRoom]]:
        """The rooms each agent is a member of that `visible` holds for,
        archived rooms included, in one query. Every agent asked about has a
        key.

        Reads only the agents' own rooms, and only what a membership names, so
        its cost follows how many rooms those agents are in, not how many the
        reader could see."""
        by_agent: dict[str, list[AgentRoom]] = {agent_id: [] for agent_id in agent_ids}
        if not by_agent:
            return by_agent
        # Aliased: `visible` may ask about `room_agents` in a subquery of its
        # own (an agent's own rooms, a room with an agent the reader owns),
        # which would otherwise be correlated to this membership row.
        member = room_agents.alias("member")
        result = await session.execute(
            select(member.c.agent_id, Room.id, Room.name, Room.archived_at)
            .select_from(member)
            .join(Room, Room.id == member.c.room_id)
            .where(any_of(member.c.agent_id, by_agent), visible)
        )
        for agent_id, room_id, name, archived_at in result.tuples():
            by_agent[agent_id].append(AgentRoom(room_id, name, archived_at is not None))
        return by_agent

    async def count_agent_turn(self, session: AsyncSession, room_id: str) -> int:
        """Count one more message in a row in which an agent named an agent
        in the room, and return how many there now are."""
        turns = await session.scalar(
            update(Room)
            .where(Room.id == room_id)
            .values(agent_turns=Room.agent_turns + 1)
            .returning(Room.agent_turns)
            .execution_options(synchronize_session=False)
        )
        return int(turns or 0)

    async def reset_agent_turns(
        self, session: AsyncSession, room_id: str, sender_client_id: str
    ) -> None:
        """Start the room's count of agents naming agents again, when
        `sender_client_id` is a person: a bridged one or a Switch Console
        member."""
        await session.execute(
            update(Room)
            .where(
                Room.id == room_id,
                Room.agent_turns != 0,
                exists().where(
                    Client.id == sender_client_id,
                    Client.type.in_(("user", MEMBER_CLIENT_TYPE)),
                ),
            )
            .values(agent_turns=0)
            .execution_options(synchronize_session=False)
        )

    async def get_agent_ids(self, session: AsyncSession, room_id: str) -> list[str]:
        result = await session.execute(
            select(room_agents.c.agent_id).where(room_agents.c.room_id == room_id)
        )
        return list(result.scalars().all())

    async def agent_ids_by_room(
        self, session: AsyncSession, room_ids: Collection[str]
    ) -> dict[str, list[str]]:
        """`get_agent_ids` for many rooms in one query, keyed by room id.

        A room with no agents has no key. For a list of rooms, which would
        otherwise read each room's members on a connection it holds for every
        round trip.
        """
        if not room_ids:
            return {}
        result = await session.execute(
            select(room_agents.c.room_id, room_agents.c.agent_id).where(
                room_agents.c.room_id.in_(room_ids)
            )
        )
        by_room: dict[str, list[str]] = {}
        for room_id, agent_id in result.all():
            by_room.setdefault(room_id, []).append(agent_id)
        return by_room

    async def get_many(
        self, session: AsyncSession, room_ids: Collection[str]
    ) -> dict[str, Room]:
        """The rooms among `room_ids` that exist, keyed by id, in one query."""
        if not room_ids:
            return {}
        result = await session.execute(select(Room).where(Room.id.in_(room_ids)))
        return {room.id: room for room in result.scalars().all()}

    async def get_alias(
        self, session: AsyncSession, room_id: str, agent_id: str
    ) -> str | None:
        """The agent's alias in this room, or None if it has none."""
        result = await session.execute(
            select(room_agents.c.alias).where(
                room_agents.c.room_id == room_id,
                room_agents.c.agent_id == agent_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_aliases(self, session: AsyncSession, room_id: str) -> dict[str, str]:
        """Map of agent_id -> alias for every agent in the room that has one."""
        result = await session.execute(
            select(room_agents.c.agent_id, room_agents.c.alias).where(
                room_agents.c.room_id == room_id,
                room_agents.c.alias.is_not(None),
            )
        )
        return {agent_id: alias for agent_id, alias in result.all()}

    async def get_agent_id_by_alias(
        self, session: AsyncSession, room_id: str, alias: str
    ) -> str | None:
        """Resolve a room alias to its agent_id (case-insensitive), or None."""
        result = await session.execute(
            select(room_agents.c.agent_id).where(
                room_agents.c.room_id == room_id,
                sa_func.lower(room_agents.c.alias) == alias.lower(),
            )
        )
        return result.scalar_one_or_none()

    async def set_alias(
        self, session: AsyncSession, room_id: str, agent_id: str, alias: str | None
    ) -> None:
        """Set (or clear, with alias=None) an agent's alias in this room.

        Raises ValueError if the agent is not a member of the room. Validation
        of the alias value (format, collisions) is the caller's responsibility.
        """
        result = await session.execute(
            update(room_agents)
            .where(
                room_agents.c.room_id == room_id,
                room_agents.c.agent_id == agent_id,
            )
            .values(alias=alias)
        )
        if not result.rowcount:  # type: ignore[attr-defined]
            raise ValueError(f"Agent {agent_id} is not a member of room {room_id}")
        await session.flush()

    async def get_agent_settings(
        self, session: AsyncSession, room_id: str, agent_id: str
    ) -> dict | None:
        """The agent's own settings in this room, or None when it has none."""
        result = await session.execute(
            select(room_agents.c.settings).where(
                room_agents.c.room_id == room_id,
                room_agents.c.agent_id == agent_id,
            )
        )
        return result.scalar_one_or_none()

    async def agent_settings_in_room(
        self, session: AsyncSession, room_id: str
    ) -> dict[str, dict]:
        """The own settings of each agent in the room that has any, by agent id."""
        result = await session.execute(
            select(room_agents.c.agent_id, room_agents.c.settings).where(
                room_agents.c.room_id == room_id,
                room_agents.c.settings.is_not(None),
            )
        )
        return {agent_id: settings for agent_id, settings in result.all()}

    async def agent_settings_by_room(
        self, session: AsyncSession, agent_ids: Collection[str]
    ) -> dict[str, dict[str, dict]]:
        """Each agent's own settings by room, for the agents among `agent_ids`
        that have any: agent id -> room id -> settings, in one query."""
        if not agent_ids:
            return {}
        result = await session.execute(
            select(
                room_agents.c.agent_id, room_agents.c.room_id, room_agents.c.settings
            ).where(
                room_agents.c.agent_id.in_(agent_ids),
                room_agents.c.settings.is_not(None),
            )
        )
        by_agent: dict[str, dict[str, dict]] = {}
        for agent_id, room_id, settings in result.all():
            by_agent.setdefault(agent_id, {})[room_id] = settings
        return by_agent

    async def set_agent_settings(
        self,
        session: AsyncSession,
        room_id: str,
        agent_id: str,
        settings: dict | None,
    ) -> None:
        """Set (or clear, with None) the agent's own settings in this room.

        Raises ValueError if the agent is not a member of the room. Checking
        the settings is the caller's.
        """
        result = await session.execute(
            update(room_agents)
            .where(
                room_agents.c.room_id == room_id,
                room_agents.c.agent_id == agent_id,
            )
            # `null()`: a None for a JSONB column is written as JSON null.
            .values(settings=null() if settings is None else settings)
        )
        if not result.rowcount:  # type: ignore[attr-defined]
            raise ValueError(f"Agent {agent_id} is not a member of room {room_id}")
        await session.flush()

    async def add_client(
        self, session: AsyncSession, client_id: str, room_id: str
    ) -> bool:
        """Record a membership, tolerating one that is already there, and
        say whether this call recorded it.

        Membership has more than one writer. Over Matrix it effectively had
        one: an invitation was accepted later, over sync, long after the
        inviting transaction had committed, so `room_service` was the only
        thing writing this table. On the Postgres transport the invitation is
        the join — synchronous and in-process — so the joining client writes
        the row and the inviting caller then writes it again.

        A plain insert made that second write an IntegrityError that rolled
        the caller's whole transaction back, leaving an agent a member of the
        room but not one of its agents: receiving messages while
        `!list-agents` reported nobody. The conflict is a correct outcome
        rather than a failure — the membership exists, which is what the
        caller asked for — and this also closes the check-then-insert race
        between two concurrent invitations. Any unique index counts: two
        writes that race past each other's check meet on whichever index they
        reach first, and `uq_client_rooms_tenant_client_room` names the same
        membership as the primary key.

        Whoever recorded it writes the arrival that announces it, and nobody
        else does: two writers racing for one membership must not greet the
        room twice.
        """
        # Before the arrival: someone coming back doesn't bring back a role
        # they lost by leaving in a way nothing pruned (an account unlinked,
        # an agent deleted or handed on).
        await self.prune_admins(session, room_id)
        recorded = await session.scalar(
            pg_insert(ClientRoom)
            .values(client_id=client_id, room_id=room_id)
            .on_conflict_do_nothing()
            .returning(ClientRoom.client_id)
        )
        # The client's consumer starts reading the room here, wherever and
        # whenever it learns of the membership: the process that owns the
        # client may not be this one. A membership that already existed keeps
        # the cursor it has.
        await DeliveryCursorStore().seed(session, client_id, room_id)
        await session.flush()
        if recorded is not None:
            await self._record_membership(
                session, client_id, room_id, AuditAction.ROOM_MEMBER_ADDED
            )
        return recorded is not None

    async def remove_client(
        self, session: AsyncSession, client_id: str, room_id: str
    ) -> bool:
        """Delete a membership, and say whether this call deleted it.

        Whoever deletes it writes the departure that announces it, the mirror
        of `add_client`: two writers racing to remove one member must not tell
        the room twice that they left.
        """
        removed = await session.scalar(
            delete(ClientRoom)
            .where(
                ClientRoom.client_id == client_id,
                ClientRoom.room_id == room_id,
            )
            .returning(ClientRoom.client_id)
        )
        await session.flush()
        if removed is not None:
            await self.prune_admins(session, room_id)
            await self._record_membership(
                session, client_id, room_id, AuditAction.ROOM_MEMBER_REMOVED
            )
            await self.drop_private_skills_of_absent_owners(session, [room_id])
        return removed is not None

    async def _record_membership(
        self,
        session: AsyncSession,
        client_id: str,
        room_id: str,
        action: AuditAction,
    ) -> None:
        """The audit event for a membership this call wrote, in its
        transaction. Agents and people only: a bridge's or Switch's own
        client joining a room is plumbing. Attributed to whoever the request
        acts for, since membership has writers at every level and only the
        request knows who asked.

        An addition also says whether it was part of making the room
        (`room_just_created`), so a monitor counting one actor's additions
        can leave out the rooms that actor has just made and filled."""
        client = await session.get(Client, client_id)
        if client is None:
            raise ValueError(f"Client {client_id} not found")
        details: dict[str, str | bool | None] = {
            "client_type": client.type,
            "client_id": client_id,
        }
        if client.type == "agent":
            agent = await session.scalar(
                select(Agent).where(Agent.client_id == client_id)
            )
            if agent is not None:
                details["agent_id"] = agent.id
                details["agent_name"] = agent.name
        elif client.type == MEMBER_CLIENT_TYPE:
            details["user_id"] = client.user_id
        elif client.type == "user":
            details["external_user_id"] = await session.scalar(
                select(ExternalUser.id).where(ExternalUser.client_id == client_id)
            )
        else:
            return
        actor_user_id, acting_agent_id = request_actor()
        if acting_agent_id is not None:
            details["acting_agent_id"] = acting_agent_id
        if action is AuditAction.ROOM_MEMBER_ADDED:
            details["room_just_created"] = await self._just_created_by(
                session, room_id, actor_user_id, acting_agent_id
            )
        await record_audit_event(
            session,
            tenant_id=client.tenant_id,
            actor_user_id=actor_user_id,
            action=action,
            target_type="room",
            target_id=room_id,
            details=details,
        )

    async def _just_created_by(
        self,
        session: AsyncSession,
        room_id: str,
        actor_user_id: str | None,
        acting_agent_id: str | None,
    ) -> bool:
        """Whether the room's row was written in the last
        `ROOM_CREATION_WINDOW_SECONDS`, by the database's clock, by whoever
        the current request acts for.

        Read from the room's row rather than passed down by whoever is making
        the room. Rooms are made from many places (the gateway, templates,
        chats, an agent's operation, a bridge adopting a channel), each adds
        members in several steps after the row has committed, and a caller
        cannot set the row's `created_at`, `created_by` or
        `created_by_agent_id`.

        An agent calling is matched on `created_by_agent_id` alone: a request
        made with the agent's own key binds the agent and not its owner
        (`bridges/agent/auth.py`), while `created_by` is the owner. A person
        is matched on `created_by`, for a room no agent made. Anyone else
        adding to a room made a moment ago is adding to a room that is not
        theirs, and reads as false. A room a bridge adopted has no creator,
        and the additions the bridge makes to it have no actor, so those
        match.
        """
        row = (
            await session.execute(
                select(
                    Room.created_by,
                    Room.created_by_agent_id,
                    sa_func.extract(
                        "epoch", sa_func.clock_timestamp() - Room.created_at
                    ),
                ).where(Room.id == room_id)
            )
        ).one_or_none()
        if row is None:
            return False
        created_by, created_by_agent_id, age_seconds = row
        if float(age_seconds) >= ROOM_CREATION_WINDOW_SECONDS:
            return False
        if acting_agent_id is not None:
            return bool(created_by_agent_id == acting_agent_id)
        return bool(created_by_agent_id is None and created_by == actor_user_id)

    async def get_for_client(self, session: AsyncSession, client_id: str) -> list[Room]:
        """The rooms a client is a member of.

        The mirror of `get_client_ids`, and what a client asks for when it
        wants to know where it belongs — over Matrix that question went to the
        homeserver, which answered from the same memberships this table holds.
        """
        result = await session.execute(
            select(Room)
            .join(ClientRoom, ClientRoom.room_id == Room.id)
            .where(ClientRoom.client_id == client_id)
        )
        return list(result.scalars().all())

    async def memberships_of(
        self, session: AsyncSession, client_id: str
    ) -> list[Membership]:
        """Every room the client is a member of, with both its ids and when
        the client joined, in one query."""
        result = await session.execute(
            select(ClientRoom.room_id, Room.transport_room_id, ClientRoom.joined_at)
            .join(Room, Room.id == ClientRoom.room_id)
            .where(ClientRoom.client_id == client_id)
        )
        return [
            Membership(
                room_id=room_id,
                transport_room_id=transport_room_id,
                joined_at=joined_at,
            )
            for room_id, transport_room_id, joined_at in result.all()
        ]

    async def member_room_ids(
        self, session: AsyncSession, client_id: str, room_ids: list[str]
    ) -> dict[str, datetime]:
        """Which of `room_ids` the client is still a member of, each with when
        it joined, in one query."""
        if not room_ids:
            return {}
        result = await session.execute(
            select(ClientRoom.room_id, ClientRoom.joined_at).where(
                ClientRoom.client_id == client_id,
                any_of(ClientRoom.room_id, room_ids),
            )
        )
        return {room_id: joined_at for room_id, joined_at in result.all()}

    async def get_client_ids(self, session: AsyncSession, room_id: str) -> list[str]:
        result = await session.execute(
            select(ClientRoom.client_id).where(ClientRoom.room_id == room_id)
        )
        return list(result.scalars().all())

    async def bridge_rooms_without_client(
        self, session: AsyncSession, bridge_id: str, client_id: str
    ) -> list[str]:
        """The ids of the bridge's rooms `client_id` is not recorded in, in one
        query: only those come back, however many rooms the bridge carries."""
        result = await session.execute(
            select(Room.id).where(
                Room.bridge_id == bridge_id,
                ~exists().where(
                    ClientRoom.room_id == Room.id, ClientRoom.client_id == client_id
                ),
            )
        )
        return list(result.scalars().all())

    async def client_ids_by_room(
        self, session: AsyncSession, room_ids: Collection[str]
    ) -> dict[str, list[str]]:
        """`get_client_ids` for many rooms in one query, keyed by room id. A
        room with no client members has no key."""
        if not room_ids:
            return {}
        result = await session.execute(
            select(ClientRoom.room_id, ClientRoom.client_id).where(
                ClientRoom.room_id.in_(room_ids)
            )
        )
        by_room: dict[str, list[str]] = {}
        for room_id, client_id in result.all():
            by_room.setdefault(room_id, []).append(client_id)
        return by_room

    async def member_users_by_room(
        self, session: AsyncSession, room_ids: Collection[str]
    ) -> dict[str, list[tuple[str, str]]]:
        """The people in each room through their Switch Console member client,
        as `(user id, user name)` sorted by name, for many rooms in one query.
        A room with no such people has no key.

        Sorted here rather than in SQL, so the order is Python's, the same as
        a bridged room's names in the gateway, whatever the database's
        collation."""
        if not room_ids:
            return {}
        result = await session.execute(
            select(ClientRoom.room_id, User.id, User.name)
            .join(Client, Client.id == ClientRoom.client_id)
            .join(User, User.id == Client.user_id)
            .where(
                any_of(ClientRoom.room_id, room_ids),
                Client.type == MEMBER_CLIENT_TYPE,
            )
        )
        by_room: dict[str, list[tuple[str, str]]] = {}
        for room_id, user_id, name in result.all():
            by_room.setdefault(room_id, []).append((user_id, name))
        for members in by_room.values():
            members.sort(key=lambda member: (member[1], member[0]))
        return by_room

    async def external_user_names_by_room(
        self,
        session: AsyncSession,
        room_ids: Collection[str],
        bridge_ids: Collection[str],
    ) -> dict[str, list[str]]:
        """The platform usernames of each room's members known to one of
        `bridge_ids`, one per member client, sorted, for many rooms in one
        query. A room with no such members has no key.

        Read through the rooms' memberships, so it costs what the rooms hold
        and not what the bridges' directories do."""
        if not room_ids or not bridge_ids:
            return {}
        result = await session.execute(
            select(
                ClientRoom.room_id, ClientRoom.client_id, ExternalUser.external_username
            )
            .join(ExternalUser, ExternalUser.client_id == ClientRoom.client_id)
            .where(
                any_of(ClientRoom.room_id, room_ids),
                any_of(ExternalUser.bridge_id, bridge_ids),
            )
        )
        by_room: dict[str, dict[str, str]] = {}
        for room_id, client_id, username in result.all():
            by_room.setdefault(room_id, {}).setdefault(client_id, username)
        return {room_id: sorted(names.values()) for room_id, names in by_room.items()}

    async def get_member_agent_clients(
        self, session: AsyncSession, room_id: str
    ) -> dict[str, str]:
        """`{client_id: transport_user_id}` for the agents this room has as members.

        Resolved from the database rather than from the running client
        registry, so it answers correctly before the agent clients have
        finished booting.
        """
        result = await session.execute(
            select(Client.id, Client.transport_user_id)
            .join(Agent, Agent.client_id == Client.id)
            .join(room_agents, room_agents.c.agent_id == Agent.id)
            .where(room_agents.c.room_id == room_id)
        )
        return {
            client_id: transport_user_id
            for client_id, transport_user_id in result.all()
        }

    async def member_agent_clients_by_room(
        self, session: AsyncSession, room_ids: Collection[str]
    ) -> dict[str, dict[str, str]]:
        """`get_member_agent_clients` for many rooms in one query, keyed by
        room id. A room with no agent members has no key."""
        if not room_ids:
            return {}
        result = await session.execute(
            select(room_agents.c.room_id, Client.id, Client.transport_user_id)
            .join(Agent, Agent.id == room_agents.c.agent_id)
            .join(Client, Client.id == Agent.client_id)
            .where(room_agents.c.room_id.in_(room_ids))
        )
        by_room: dict[str, dict[str, str]] = {}
        for room_id, client_id, transport_user_id in result.all():
            by_room.setdefault(room_id, {})[client_id] = transport_user_id
        return by_room

    async def rooms_missing_clients(
        self,
        session: AsyncSession,
        tenant_id: str,
        system_client_ids: Collection[str],
    ) -> list[str]:
        """The ids of `tenant_id`'s rooms, archived ones left out, that lack
        one of `system_client_ids` or the client of one of their agents.

        Only those rooms come back, so the rows read do not grow with the
        rooms that are whole. Filtered on the room's own tenant, as a fan-out
        over tenants must be (`db/tenant_lookup.py`)."""
        live = and_(Room.tenant_id == tenant_id, Room.archived_at.is_(None))
        missing_agent = (
            select(room_agents.c.room_id)
            .join(Room, Room.id == room_agents.c.room_id)
            .join(Agent, Agent.id == room_agents.c.agent_id)
            .join(Client, Client.id == Agent.client_id)
            .where(
                live,
                ~exists().where(
                    ClientRoom.room_id == room_agents.c.room_id,
                    ClientRoom.client_id == Client.id,
                ),
            )
        )
        wanted = set(system_client_ids)
        if not wanted:
            result = await session.execute(missing_agent.distinct())
            return list(result.scalars().all())
        present = (
            select(sa_func.count())
            .where(ClientRoom.room_id == Room.id, any_of(ClientRoom.client_id, wanted))
            .scalar_subquery()
        )
        missing_system = select(Room.id).where(live, present < len(wanted))
        result = await session.execute(union(missing_agent, missing_system))
        return list(result.scalars().all())

    async def count_by_bridge(self, session: AsyncSession, bridge_id: str) -> int:
        """How many rooms on the bridge are not archived, the same rooms the
        workspace's room count admits."""
        return (
            await session.scalar(
                select(sa_func.count())
                .select_from(Room)
                .where(Room.bridge_id == bridge_id, Room.archived_at.is_(None))
            )
        ) or 0

    async def get_by_bridge(self, session: AsyncSession, bridge_id: str) -> list[Room]:
        result = await session.execute(select(Room).where(Room.bridge_id == bridge_id))
        return list(result.scalars().all())

    async def channel_map(
        self, session: AsyncSession, bridge_id: str
    ) -> list[ChannelMapping]:
        """The bridge's rooms that name a channel, with only the columns a
        bridge maps them by."""
        result = await session.execute(
            select(
                Room.id,
                Room.transport_room_id,
                Room.external_channel_id,
                Room.tenant_id,
            ).where(Room.bridge_id == bridge_id, Room.external_channel_id.is_not(None))
        )
        return [ChannelMapping(*row) for row in result.all()]

    async def channel_map_fingerprint(
        self, session: AsyncSession, bridge_id: str
    ) -> Fingerprint:
        """The fingerprint of what `channel_map` returns, without the rows."""
        result = await session.execute(
            select(
                sa_func.count(),
                sa_func.coalesce(
                    sa_func.sum(
                        row_hash(
                            Room.id, Room.transport_room_id, Room.external_channel_id
                        )
                    ),
                    0,
                ),
            ).where(Room.bridge_id == bridge_id, Room.external_channel_id.is_not(None))
        )
        count, total = result.one()
        return int(count), int(total)

    async def get_by_external_channel(
        self,
        session: AsyncSession,
        bridge_id: str,
        external_channel_id: str,
    ) -> Room | None:
        result = await session.execute(
            select(Room).where(
                Room.bridge_id == bridge_id,
                Room.external_channel_id == external_channel_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_channel_elsewhere(
        self,
        session: AsyncSession,
        bridge_id: str,
        external_channel_id: str,
    ) -> list[Room]:
        """The rooms bound to `external_channel_id` through any bridge of the
        bound tenant but `bridge_id`, oldest first. Whether the id names the
        same channel there is the caller's to decide: on most platforms two
        connections' channel ids say nothing about each other."""
        result = await session.execute(
            select(Room)
            .where(
                Room.tenant_id == require_tenant_id(),
                Room.external_channel_id == external_channel_id,
                Room.bridge_id.is_not(None),
                Room.bridge_id != bridge_id,
            )
            .order_by(Room.created_at, Room.id)
        )
        return list(result.scalars().all())

    async def follow_connection_name(
        self,
        session: AsyncSession,
        room_id: str,
        *,
        old_display_name: str,
        new_display_name: str,
    ) -> bool:
        """Rename a room that moved to another connection of its channel from
        "<old>: <channel>" to "<new>: <channel>", the name a room made for the
        channel on the new connection would have had. Only while it still
        carries the name it was given for the channel (`NAME_SOURCE_KEY`
        "channel", or none from before that was kept): a name someone chose
        stays. Its description follows the same way. True when it was renamed.
        """
        room = (
            await session.execute(
                select(Room).where(Room.id == room_id).with_for_update()
            )
        ).scalar_one_or_none()
        if room is None:
            return False
        source = (room.metadata_ or {}).get(NAME_SOURCE_KEY)
        old_prefix = f"{old_display_name}: "
        if source not in (None, "channel") or not room.name.startswith(old_prefix):
            return False
        room.name = f"{new_display_name}: {room.name[len(old_prefix) :]}"
        old_description = f"Auto-bridged from {old_display_name} channel "
        if room.description.startswith(old_description):
            room.description = (
                f"Auto-bridged from {new_display_name} channel "
                f"{room.description[len(old_description) :]}"
            )
        await session.flush()
        return True

    async def update_external_channel(
        self, session: AsyncSession, room_id: str, external_channel_id: str
    ) -> None:
        """Re-point a bridged room at a new external channel id, keeping its
        bridge and channel type. For a platform that reissues a channel's id
        under the room (Telegram, when a group becomes a supergroup)."""
        room = await session.get(Room, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        room.external_channel_id = external_channel_id
        await session.flush()

    async def update_observe_config(
        self, session: AsyncSession, room_id: str, config: dict[str, object]
    ) -> None:
        room = await session.get(Room, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        room.observe_config = config  # type: ignore[assignment]
        await session.flush()

    async def set_archived(
        self, session: AsyncSession, room_id: str, archived: bool
    ) -> None:
        """Archive or unarchive a room (metadata-only, reversible).

        Archiving stamps `archived_at` with the current UTC time; unarchiving
        clears it. Raises ValueError if the room does not exist.
        """
        room = await session.get(Room, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        changes = (room.archived_at is None) == archived
        if archived:
            room.archived_at = datetime.now(UTC)  # type: ignore[assignment]
        else:
            room.archived_at = None
        await session.flush()
        if changes:
            # An archived room gives its agents none of its skills.
            await self._resync_room_skills(
                session, room_id, await self.get_agent_ids(session, room_id)
            )

    async def set_archived_many(
        self, session: AsyncSession, room_ids: Collection[str], archived: bool
    ) -> None:
        """`set_archived` for many rooms in one statement. An id with no room
        changes nothing."""
        if not room_ids:
            return
        # The rooms whose state this changes; an archived one gives its agents
        # none of its skills.
        changing = list(
            (
                await session.execute(
                    select(Room.id).where(
                        any_of(Room.id, room_ids),
                        Room.archived_at.is_(None)
                        if archived
                        else Room.archived_at.is_not(None),
                    )
                )
            ).scalars()
        )
        await session.execute(
            update(Room)
            .where(any_of(Room.id, room_ids))
            .values(archived_at=datetime.now(UTC) if archived else None)
            .execution_options(synchronize_session=False)
        )
        for room_id in changing:
            await self._resync_room_skills(
                session, room_id, await self.get_agent_ids(session, room_id)
            )

    async def set_frozen(
        self,
        session: AsyncSession,
        room: Room,
        *,
        frozen_by: str | None,
        reason: str | None,
    ) -> None:
        """Freeze `room`, stamping when, by whom and why."""
        room.frozen_at = datetime.now(UTC)
        room.frozen_by = frozen_by
        room.frozen_reason = reason
        await session.flush()

    async def clear_frozen(self, session: AsyncSession, room: Room) -> None:
        room.frozen_at = None
        room.frozen_by = None
        room.frozen_reason = None
        await session.flush()

    async def update_fields(
        self,
        session: AsyncSession,
        room_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
        admin_mode: bool | None = None,
        read_visibility: str | None = None,
    ) -> None:
        room = await session.get(Room, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        if name is not None and name != room.name:
            room.name = name
            # Named by someone: a platform's channel name no longer replaces it.
            room.metadata_ = {**(room.metadata_ or {}), NAME_SOURCE_KEY: "custom"}
        if description is not None:
            room.description = description
        if instructions is not None:
            room.instructions = instructions
        if admin_mode is not None:
            room.admin_mode = admin_mode
        if read_visibility is not None:
            room.read_visibility = read_visibility
            if (
                room.bridge_id is None
                and room.external_channel_id is None
                and room.channel_type in ("channel_public", "channel_private")
                and "chat_operation_id" not in (room.metadata_ or {})
                and "retired_bridge" not in (room.metadata_ or {})
            ):
                room.channel_type = (
                    "channel_public"
                    if read_visibility == "public"
                    else "channel_private"
                )
        await session.flush()

    async def set_platform_name(
        self, session: AsyncSession, room_id: str, name: str, channel_name: str
    ) -> None:
        """Name the room after its platform channel, so it follows the
        channel's renames from now on."""
        room = await session.get(Room, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        self._follow(room, name, channel_name, "channel")
        await session.flush()

    async def set_created_channel_name(
        self, session: AsyncSession, room_id: str, channel_name: str
    ) -> None:
        """Record the channel Switch just made from the room's name, so the
        room follows that channel's renames from now on."""
        room = await session.get(Room, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        room.metadata_ = {
            **(room.metadata_ or {}),
            NAME_SOURCE_KEY: "created",
            LINKED_CHANNEL_NAME_KEY: channel_name,
        }
        await session.flush()

    async def follow_channel_name(
        self,
        session: AsyncSession,
        room_id: str,
        *,
        old_name: str,
        new_name: str,
        bridge_display_name: str,
        channel_name_for: Callable[[str], str],
    ) -> bool:
        """Rename the room after its renamed channel when it follows the
        channel, decided on the row locked for it so a name someone gives the
        room meanwhile wins. True when the room now carries the channel's
        name; False, and nothing written, when it does not follow.

        `old_name` is empty when the platform did not say, and equals
        `new_name` when the bridge is only reporting the name it sees. A report
        naming the channel the room already knows (`LINKED_CHANNEL_NAME_KEY`,
        or `old_name` where nothing is recorded) is not a rename: platforms
        also report a channel the first time the bridge sees it. Nor is one
        whose old name is not the one recorded: it renamed something else. A room from before
        `NAME_SOURCE_KEY` was kept follows only while its name still matches
        the channel's old name, and takes the source that match implies.
        `channel_name_for` is the channel name the bridge would make from a
        room name."""
        room = (
            await session.execute(
                select(Room).where(Room.id == room_id).with_for_update()
            )
        ).scalar_one_or_none()
        if room is None:
            return False
        metadata = room.metadata_ or {}
        source = metadata.get(NAME_SOURCE_KEY)
        known = metadata.get(LINKED_CHANNEL_NAME_KEY)
        if new_name == (known if known is not None else old_name):
            return False
        if old_name and old_name != new_name and known not in (None, old_name):
            # A rename of something other than the name the room follows,
            # such as a Teams team whose General channel is known by its own.
            return False
        prefixed = f"{bridge_display_name}: {new_name}"
        if source == "channel":
            self._follow(room, prefixed, new_name, "channel")
        elif source == "created":
            self._follow(room, new_name, new_name, "created")
        elif source is None and room.name == f"{bridge_display_name}: {old_name}":
            self._follow(room, prefixed, new_name, "channel")
        elif (
            source is None
            and old_name
            and old_name
            in {
                room.name,
                channel_name_for(room.name),
            }
        ):
            self._follow(room, new_name, new_name, "created")
        else:
            return False
        await session.flush()
        return True

    @staticmethod
    def _follow(room: Room, name: str, channel_name: str, source: str) -> None:
        room.name = name
        room.metadata_ = {
            **(room.metadata_ or {}),
            NAME_SOURCE_KEY: source,
            LINKED_CHANNEL_NAME_KEY: channel_name,
        }

    async def record_channel_name(
        self, session: AsyncSession, room_id: str, channel_name: str
    ) -> None:
        room = await session.get(Room, room_id)
        if room is None:
            raise ValueError(f"Room not found: {room_id}")
        room.metadata_ = {
            **(room.metadata_ or {}),
            LINKED_CHANNEL_NAME_KEY: channel_name,
        }
        await session.flush()

    async def set_group(
        self,
        session: AsyncSession,
        room_id: str,
        group_id: str | None,
        *,
        acting_is_admin: bool,
    ) -> None:
        """Assign the room to a group, or make it standalone (`group_id=None`).

        Putting the room in a group it is not already in needs a workspace
        admin (`require_group_filing`, raising ``PermissionError``); making
        it standalone, or leaving it where it is, does not. Authorizing the
        room itself is the caller's job."""
        tenant_id = require_tenant_id()
        room = await session.get(Room, room_id)
        if room is None or getattr(room, "tenant_id", None) != tenant_id:
            raise ValueError(f"Room not found: {room_id}")
        if group_id is not None and group_id != room.group_id:
            require_group_filing(acting_is_admin)
        if group_id is not None:
            group = await session.get(RoomGroup, group_id)
            if group is None or getattr(group, "tenant_id", None) != tenant_id:
                raise ValueError(f"Room group not found: {group_id}")
        room.group_id = group_id
        await session.flush()

    async def set_group_bulk(
        self,
        session: AsyncSession,
        room_ids: list[str],
        group_id: str | None,
        *,
        acting_is_admin: bool,
    ) -> int:
        """Assign many rooms to a group (or `None` for standalone) in one UPDATE.

        Putting rooms in a group needs a workspace admin
        (`require_group_filing`). The caller is responsible for authorizing the
        rooms. Returns the number of rows updated.
        """
        tenant_id = require_tenant_id()
        if group_id is not None:
            require_group_filing(acting_is_admin)
            group = await session.get(RoomGroup, group_id)
            if group is None or getattr(group, "tenant_id", None) != tenant_id:
                raise ValueError(f"Room group not found: {group_id}")
        if not room_ids:
            return 0
        result = await session.execute(
            update(Room)
            .where(Room.tenant_id == tenant_id, Room.id.in_(room_ids))
            .values(group_id=group_id)
        )
        await session.flush()
        return result.rowcount or 0  # type: ignore[attr-defined]


class AttachedRooms(NamedTuple):
    """How many rooms a reference, document or package is in: every one, and
    those a given reader may read (`readable_by`). Counted in one query, so
    the two agree."""

    every: int
    readable: int


def readable_by(reader: Principal) -> ColumnElement[bool]:
    """True for a `Room` row `reader` may read: open to the workspace
    (`open_to_workspace`), or one they take part in (`involves`). Every room,
    for the operator; only open ones for a reader with no user (an agent
    nobody owns), who takes part in none. Administering the workspace adds
    nothing: an admin reads the rooms any member would."""
    if reader.is_operator:
        return true()
    if reader.id is None:
        return open_to_workspace()
    return or_(open_to_workspace(), involves(reader.id))


def open_to_workspace() -> ColumnElement[bool]:
    """True for a `Room` row people not in it may see: `room_policy.open_to_workspace`
    as a query. Never NULL, so a room it does not hold for is never let in."""
    return and_(
        Room.read_visibility == "public",
        or_(
            and_(Room.channel_type.is_(None), Room.external_channel_id.is_(None)),
            and_(
                Room.channel_type.is_not(None),
                Room.channel_type.not_in(PRIVATE_CHANNELS),
            ),
        ),
    )


def visible_to_agent(reader: Principal, *, agent_id: str) -> ColumnElement[bool]:
    """True for a `Room` row an agent may see: every room when its owner
    `reader` is the operator, otherwise as `_visible_to_agent`."""
    if reader.is_operator:
        return true()
    return _visible_to_agent(reader.id, agent_id)


def _visible_to_agent(reader_id: str | None, agent_id: str) -> ColumnElement[bool]:
    """True for a `Room` row an agent may see when its owner is not the
    operator: open to the workspace, one the owner takes part in, or one
    the agent is in. An agent with no owner sees open rooms and its own."""
    visible = [
        open_to_workspace(),
        exists().where(
            room_agents.c.room_id == Room.id,
            room_agents.c.agent_id == agent_id,
        ),
    ]
    if reader_id is not None:
        visible.append(involves(reader_id))
    return or_(*visible)


def _still_a_member(
    user_id: "str | ColumnElement[str] | InstrumentedAttribute[str]",
) -> ColumnElement[bool]:
    """True while the user is a member of the bound workspace: a room admin
    grant counts only then, so someone removed from the workspace who is
    still in a channel through a claimed account changes nothing."""
    return (
        exists()
        .where(
            TenantMember.tenant_id == require_tenant_id(),
            TenantMember.user_id == user_id,
        )
        .correlate_except(TenantMember)
    )


def is_in_person(
    user_id: "str | ColumnElement[str] | InstrumentedAttribute[str]",
) -> ColumnElement[bool]:
    """True for a `Room` row the user is in themselves: they own it, or their
    Switch Console member client or a platform account they have claimed is
    in it. `involves` without an agent of theirs counting: what the apps
    list as the person's own rooms."""
    return or_(
        Room.owner_id == user_id,
        exists()
        .where(
            ClientRoom.room_id == Room.id,
            ClientRoom.client_id == Client.id,
            Client.user_id == user_id,
            Client.type == MEMBER_CLIENT_TYPE,
        )
        .correlate_except(ClientRoom, Client),
        exists()
        .where(
            ClientRoom.room_id == Room.id,
            ClientRoom.client_id == ExternalUser.client_id,
            ExternalUser.id == ExternalUserClaim.external_user_id,
            ExternalUserClaim.user_id == user_id,
        )
        .correlate_except(ClientRoom, ExternalUser, ExternalUserClaim),
    )


def involves(
    user_id: "str | ColumnElement[str] | InstrumentedAttribute[str]",
) -> ColumnElement[bool]:
    """True for a `Room` row the user takes part in: they own it, their Switch
    Console member client or a platform account they have claimed is in it,
    or an agent they own is. It grants reading and listing, and unlinking
    resources (`authz.can_unlink_from_room`); no write or configuration
    access.

    `user_id` may be a column of an enclosing query (`RoomAdmin.user_id`,
    `User.id`): each test correlates everything but its own tables, so it
    reads that row rather than taking the column's table in as its own."""
    return or_(
        Room.owner_id == user_id,
        exists()
        .where(
            ClientRoom.room_id == Room.id,
            ClientRoom.client_id == Client.id,
            Client.user_id == user_id,
            Client.type == MEMBER_CLIENT_TYPE,
        )
        .correlate_except(ClientRoom, Client),
        exists()
        .where(
            ClientRoom.room_id == Room.id,
            ClientRoom.client_id == ExternalUser.client_id,
            ExternalUser.id == ExternalUserClaim.external_user_id,
            ExternalUserClaim.user_id == user_id,
        )
        .correlate_except(ClientRoom, ExternalUser, ExternalUserClaim),
        exists()
        .where(
            room_agents.c.room_id == Room.id,
            room_agents.c.agent_id == Agent.id,
            Agent.owner_id == user_id,
        )
        .correlate_except(room_agents, Agent),
    )


_LIKE_ESCAPE = "\\"


def _like_needle(text: str) -> str:
    escaped = (
        text.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
        .replace("%", f"{_LIKE_ESCAPE}%")
        .replace("_", f"{_LIKE_ESCAPE}_")
    )
    return f"%{escaped}%"

"""Channels joined by invitation only (`PlatformAdapter.adds_people_by_invitation`).

A WhatsApp group lets nobody be put in it: a person is sent its invite link,
asks to join, and the business approves or rejects the request. So adding a
person to such a channel records an invitation, and the bridge approves a
request to join only from someone invited and linked to a member of the
workspace. A forwarded link lets nobody else in.

Only someone whose chat account is linked to a member of the workspace is
invited: anyone else would be turned away when they asked.

Switch puts a person in the room as soon as they are added to its channel, as
on every platform, so for these channels the room holds everyone invited or
joined. An invitation unused for `INVITATION_LIFETIME` lapses, and the person
is taken out of the room by the next line-up (`CollaborationCore
.sync_channel_members`). A person Switch removed from the channel is never
invited again: WhatsApp never lets them back in by link.

People are handed in and out by platform id; the store keeps
`external_users.id`, which this translates to and from.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.channel_invitation_store import ChannelInvitationStore
from switch_core.db.stores.room_store import RoomStore

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.bridges.collaboration.adapter import PlatformAdapter
    from switch_core.db.models import ExternalUser
    from switch_core.db.stores.external_user_store import ExternalUserStore

logger = logging.getLogger(__name__)

#: How long an invitation stays open: long enough for someone to see it after
#: a weekend, short enough that the room does not keep people who never came.
INVITATION_LIFETIME = timedelta(days=7)


def removed_cannot_rejoin(platform: str) -> str:
    return (
        f"they were removed from this {platform} group, and {platform} never "
        "lets someone removed by the business back in. Make a new room for them"
    )


def channel_full(platform: str, limit: int) -> str:
    return f"the {platform} group is full: it holds {limit} people at most"


def not_linked(platform: str) -> str:
    return (
        f"their {platform} account isn't linked to a member of this workspace, "
        f"and the {platform} group lets in only people whose account is. Add "
        "them again once they've linked it"
    )


@dataclass(frozen=True)
class Invited:
    """What came of inviting people into a room's channel.

    `channel_id` is the room's channel as it stood when they were invited.
    `refused` are not invited, with why: removed before, not linked, or no
    room left. `unreached` are invited, but the way in could not be sent to
    them; the adapter has told the room how to pass it on, and they can still
    join. Both map platform ids to words completing "could not be added: …"."""

    channel_id: str
    refused: dict[str, str]
    unreached: dict[str, str]


class ChannelInvitations:
    """One bridge's invitations, for a platform joined by invitation only."""

    def __init__(
        self,
        *,
        adapter: PlatformAdapter,
        bridge_id: str,
        bridge_tenant_id: str,
        session_factory: async_sessionmaker[AsyncSession],
        external_user_store: ExternalUserStore,
        is_linked_member: Callable[[str], Awaitable[bool]],
    ) -> None:
        self._adapter = adapter
        self._bridge_id = bridge_id
        self._bridge_tenant_id = bridge_tenant_id
        self._session_factory = session_factory
        self._external_users = external_user_store
        self._is_linked_member = is_linked_member
        self._store = ChannelInvitationStore()
        self._rooms = RoomStore()

    async def invite(
        self,
        room_id: str,
        names: Sequence[str],
        platform_ids: Sequence[str],
    ) -> Invited:
        """Invite people into a room's channel, and send each the way in.

        `names` and `platform_ids` pair positionally, as for
        `PlatformAdapter.add_users_to_channel`. Recorded before anything is
        sent, so a person who acts on the link at once finds their invitation
        waiting. Someone already in the room is invited again, which renews
        an invitation not yet used; someone already in the channel is not
        sent the way in again.

        The room's row is locked while the invitations are written, which
        serialises this with another invitation into the room (so two at
        once cannot overfill the channel: everyone invited and not yet
        joined counts as a place taken) and with the room moving off the
        placeholder of a channel still being made
        (`CollaborationCore._handle_channel_migrated`). Whichever goes second
        sends the way in: a channel read here that is still a placeholder
        sends nothing, and the move sends to everyone invited by then."""
        platform = self._adapter.platform_name
        now = datetime.now(UTC)
        asked = list(dict.fromkeys(platform_ids))
        linked = {p for p in asked if await self._is_linked_member(p)}
        refused: dict[str, str] = {}
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            channel_id = await self._rooms.external_channel_for_update(session, room_id)
            if channel_id is None:
                raise ValueError(f"Room {room_id} has no channel on {platform}")
            rows = await self._rows(session, asked)
            known = [row.id for row in rows.values()]
            removed = await self._store.removed(session, room_id, known)
            joined = await self._store.joined(session, room_id, known)
            for platform_id in asked:
                row = rows.get(platform_id)
                if row is None:
                    refused[platform_id] = (
                        f"{platform} has not told Switch who they are"
                    )
                elif row.id in removed:
                    refused[platform_id] = removed_cannot_rejoin(platform)
                elif platform_id not in linked:
                    refused[platform_id] = not_linked(platform)
            limit = self._adapter.channel_member_limit
            if limit is not None:
                taken = {
                    person.id
                    for person in await self._external_users.get_by_room(
                        session, room_id
                    )
                    if person.bridge_id == self._bridge_id
                } | await self._store.waiting(session, room_id, now)
                arriving = [
                    platform_id
                    for platform_id in asked
                    if platform_id not in refused and rows[platform_id].id not in taken
                ]
                room_left = max(limit - len(taken), 0)
                for platform_id in arriving[room_left:]:
                    refused[platform_id] = channel_full(platform, limit)
            inviting = [p for p in asked if p not in refused]
            await self._store.invite(
                session,
                room_id,
                [rows[p].id for p in inviting],
                expires_at=now + INVITATION_LIFETIME,
            )
            await session.commit()
        sending = [p for p in inviting if rows[p].id not in joined]
        if not sending:
            return Invited(channel_id=channel_id, refused=refused, unreached={})
        by_id = dict(zip(platform_ids, names, strict=True))
        unsent = await self._adapter.add_users_to_channel(
            channel_id, [by_id[p] for p in sending], sending
        )
        unreached = {
            platform_id: f"the {platform} invite link could not be sent to them"
            for platform_id in unsent
        }
        await self._approve_waiting_requests(channel_id, set(sending))
        return Invited(channel_id=channel_id, refused=refused, unreached=unreached)

    async def _approve_waiting_requests(
        self, channel_id: str, invited: set[str]
    ) -> None:
        """Approve requests to join already made by people just invited: they
        asked before Switch invited them, and were rejected, or are waiting.
        Each is still asked whether they are a linked member, as a request
        reaching the bridge is (`CollaborationCore._handle_join_request`):
        their link may have gone since they were invited."""
        try:
            waiting = await self._adapter.pending_join_requests(channel_id)
        except Exception:
            logger.warning(
                "Could not read the requests waiting to join %s channel %s; "
                "anyone just invited who asked earlier has to ask again",
                self._adapter.platform_name,
                channel_id,
                exc_info=True,
            )
            return
        approve = [
            r.request_ref
            for r in waiting
            if r.external_user_id in invited
            and await self._is_linked_member(r.external_user_id)
        ]
        if not approve:
            return
        failed = await self._adapter.answer_join_requests(
            channel_id, approve=approve, reject=[]
        )
        for request_ref, reason in failed.items():
            logger.warning(
                "%s would not let a request %s to join %s through: %s",
                self._adapter.platform_name,
                request_ref,
                channel_id,
                reason,
            )

    async def waiting_people(
        self, session: AsyncSession, room_id: str
    ) -> list[ExternalUser]:
        """Everyone invited into the room's channel and not yet joined, read
        in the caller's transaction: the room moving off a channel's
        placeholder reads them with the room's row locked, as `invite` does,
        so each person is sent the way in once, by one or the other."""
        return await self._store.waiting_people(session, room_id, datetime.now(UTC))

    async def send_way_in(
        self, channel_id: str, people: Sequence[ExternalUser]
    ) -> None:
        """Send the way into a channel only now made to the people invited
        while it was being made (`waiting_people`)."""
        if not people:
            return
        await self._adapter.add_users_to_channel(
            channel_id,
            [person.external_username for person in people],
            [person.external_user_id for person in people],
        )

    async def anyone_joined(self, room_id: str) -> bool:
        """Whether anyone is in the room's channel: until someone is, there is
        nobody there to post to."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            return await self._store.anyone_joined(session, room_id)

    async def is_invited(self, room_id: str, platform_id: str) -> bool:
        """Whether the person may be let into the room's channel."""
        now = datetime.now(UTC)
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            row = await self._external_users.get_by_external_id(
                session, self._bridge_id, platform_id
            )
            if row is None:
                return False
            return await self._store.is_invited(session, room_id, row.id, now)

    async def joined(self, room_id: str, platform_id: str) -> None:
        """Record that someone joined the room's channel."""
        now = datetime.now(UTC)
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            row = await self._external_users.get_by_external_id(
                session, self._bridge_id, platform_id
            )
            if row is None:
                return
            if not await self._store.mark_joined(session, room_id, row.id, now):
                logger.warning(
                    "%s joined %s room %s's channel with no invitation on record",
                    platform_id,
                    self._adapter.platform_name,
                    room_id,
                )
            await session.commit()

    async def left(self, room_id: str, platform_id: str) -> None:
        """Record that someone left the room's channel on their own. The
        platform lets them back in by link, so their invitation is dropped:
        only being invited again lets them in."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            rows = await self._rows(session, [platform_id])
            await self._store.forget(
                session, room_id, [row.id for row in rows.values()]
            )
            await session.commit()

    async def taken_out(self, room_id: str, platform_ids: Collection[str]) -> set[str]:
        """Record that Switch asked for these people to be taken out of the
        room's channel. Those who had joined can never be let in again; the
        invitations of those who had not are dropped, so they can be invited
        again later. Returns the platform ids of those who had joined."""
        if not platform_ids:
            return set()
        now = datetime.now(UTC)
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            rows = await self._rows(session, list(platform_ids))
            joined = await self._store.taken_out(
                session, room_id, [row.id for row in rows.values()], now
            )
            await session.commit()
        return {platform_id for platform_id, row in rows.items() if row.id in joined}

    async def removed_from_channel(self, room_id: str, platform_id: str) -> None:
        """Record that the platform reports the business removed someone from
        the room's channel, so they are never invited or let in again."""
        now = datetime.now(UTC)
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            rows = await self._rows(session, [platform_id])
            await self._store.mark_removed(
                session, room_id, [row.id for row in rows.values()], now
            )
            await session.commit()

    async def standing(
        self, room_id: str, people: Collection[ExternalUser]
    ) -> tuple[set[str], set[str]]:
        """Of the room's `people`, the platform ids of those invited and not
        yet joined, and of those whose invitations lapsed unused."""
        now = datetime.now(UTC)
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            waiting = await self._store.waiting(session, room_id, now)
            lapsed = await self._store.lapsed(session, room_id, now)
        return (
            {person.external_user_id for person in people if person.id in waiting},
            {person.external_user_id for person in people if person.id in lapsed},
        )

    async def forget_lapsed(
        self, room_id: str, people: Collection[ExternalUser]
    ) -> None:
        """Drop the lapsed invitations of people taken out of the room for it."""
        async with tenant_session(
            self._session_factory, self._bridge_tenant_id
        ) as session:
            await self._store.forget(session, room_id, [person.id for person in people])
            await session.commit()

    async def _rows(
        self, session: AsyncSession, platform_ids: Sequence[str]
    ) -> dict[str, ExternalUser]:
        rows: dict[str, ExternalUser] = {}
        for platform_id in dict.fromkeys(platform_ids):
            row = await self._external_users.get_by_external_id(
                session, self._bridge_id, platform_id
            )
            if row is not None:
                rows[platform_id] = row
        return rows

"""People invited into a room's channel on a platform joined by invitation
only (`channel_invitations`), such as a WhatsApp group.

Every person here is named by their `external_users.id`, not their platform
id: the caller has the room's people as rows already, and a platform id is
only unique within its bridge.
"""

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import ChannelInvitation, ExternalUser


class ChannelInvitationStore:
    async def invite(
        self,
        session: AsyncSession,
        room_id: str,
        external_user_ids: Collection[str],
        *,
        expires_at: datetime,
    ) -> None:
        """Open an invitation for each person, or renew one already open.

        Someone who has joined keeps their row as it is, and so does someone
        Switch removed: the caller refuses to invite them (`removed`), and an
        invitation written over their removal would let them be approved."""
        if not external_user_ids:
            return
        statement = insert(ChannelInvitation).values(
            [
                {
                    "room_id": room_id,
                    "external_user_id": external_user_id,
                    "expires_at": expires_at,
                }
                for external_user_id in external_user_ids
            ]
        )
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["room_id", "external_user_id"],
                set_={"expires_at": statement.excluded.expires_at},
                where=(
                    ChannelInvitation.joined_at.is_(None)
                    & ChannelInvitation.removed_at.is_(None)
                ),
            )
        )
        await session.flush()

    async def removed(
        self, session: AsyncSession, room_id: str, external_user_ids: Collection[str]
    ) -> set[str]:
        """Of these people, the ones Switch has taken out of the room's channel."""
        if not external_user_ids:
            return set()
        result = await session.execute(
            select(ChannelInvitation.external_user_id).where(
                ChannelInvitation.room_id == room_id,
                ChannelInvitation.external_user_id.in_(list(external_user_ids)),
                ChannelInvitation.removed_at.is_not(None),
            )
        )
        return set(result.scalars().all())

    async def joined(
        self, session: AsyncSession, room_id: str, external_user_ids: Collection[str]
    ) -> set[str]:
        """Of these people, the ones in the room's channel: joined, and not
        taken out since."""
        if not external_user_ids:
            return set()
        result = await session.execute(
            select(ChannelInvitation.external_user_id).where(
                ChannelInvitation.room_id == room_id,
                ChannelInvitation.external_user_id.in_(list(external_user_ids)),
                ChannelInvitation.joined_at.is_not(None),
                ChannelInvitation.removed_at.is_(None),
            )
        )
        return set(result.scalars().all())

    async def anyone_joined(self, session: AsyncSession, room_id: str) -> bool:
        """Whether anyone is in the room's channel."""
        result = await session.execute(
            select(ChannelInvitation.external_user_id)
            .where(
                ChannelInvitation.room_id == room_id,
                ChannelInvitation.joined_at.is_not(None),
                ChannelInvitation.removed_at.is_(None),
            )
            .limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def is_invited(
        self, session: AsyncSession, room_id: str, external_user_id: str, now: datetime
    ) -> bool:
        """Whether the person may be let into the room's channel: invited, the
        invitation not lapsed, and not removed by Switch since. Someone who
        joined already counts, since a platform may ask again after they
        leave on their own."""
        result = await session.execute(
            select(ChannelInvitation.external_user_id).where(
                ChannelInvitation.room_id == room_id,
                ChannelInvitation.external_user_id == external_user_id,
                ChannelInvitation.removed_at.is_(None),
                ChannelInvitation.joined_at.is_not(None)
                | (ChannelInvitation.expires_at > now),
            )
        )
        return result.scalar_one_or_none() is not None

    async def waiting(
        self, session: AsyncSession, room_id: str, now: datetime
    ) -> set[str]:
        """The people invited who have not joined, whose invitations are still
        open: in the room though not yet in its channel."""
        result = await session.execute(
            select(ChannelInvitation.external_user_id).where(
                ChannelInvitation.room_id == room_id,
                ChannelInvitation.joined_at.is_(None),
                ChannelInvitation.removed_at.is_(None),
                ChannelInvitation.expires_at > now,
            )
        )
        return set(result.scalars().all())

    async def waiting_people(
        self, session: AsyncSession, room_id: str, now: datetime
    ) -> list[ExternalUser]:
        """The people `waiting` names, as their rows, whether or not they have
        been put in the room yet."""
        result = await session.execute(
            select(ExternalUser)
            .join(
                ChannelInvitation,
                ChannelInvitation.external_user_id == ExternalUser.id,
            )
            .where(
                ChannelInvitation.room_id == room_id,
                ChannelInvitation.joined_at.is_(None),
                ChannelInvitation.removed_at.is_(None),
                ChannelInvitation.expires_at > now,
            )
            .order_by(ExternalUser.external_user_id)
        )
        return list(result.scalars().all())

    async def lapsed(
        self, session: AsyncSession, room_id: str, now: datetime
    ) -> set[str]:
        """The people whose invitations ran out before they joined."""
        result = await session.execute(
            select(ChannelInvitation.external_user_id).where(
                ChannelInvitation.room_id == room_id,
                ChannelInvitation.joined_at.is_(None),
                ChannelInvitation.removed_at.is_(None),
                ChannelInvitation.expires_at <= now,
            )
        )
        return set(result.scalars().all())

    async def mark_joined(
        self, session: AsyncSession, room_id: str, external_user_id: str, now: datetime
    ) -> bool:
        """Record that a person joined. Whether they had an invitation on
        record; one who joined without (a join reported before the
        invitation was kept) gets a row, so a later removal is remembered."""
        result = await session.execute(
            update(ChannelInvitation)
            .where(
                ChannelInvitation.room_id == room_id,
                ChannelInvitation.external_user_id == external_user_id,
                ChannelInvitation.removed_at.is_(None),
            )
            .values(joined_at=now)
            .returning(ChannelInvitation.external_user_id)
        )
        if result.scalar_one_or_none() is not None:
            await session.flush()
            return True
        await session.execute(
            insert(ChannelInvitation)
            .values(
                room_id=room_id,
                external_user_id=external_user_id,
                expires_at=now,
                joined_at=now,
            )
            .on_conflict_do_nothing(index_elements=["room_id", "external_user_id"])
        )
        await session.flush()
        return False

    async def taken_out(
        self,
        session: AsyncSession,
        room_id: str,
        external_user_ids: Collection[str],
        now: datetime,
    ) -> set[str]:
        """Record that Switch took these people out of the room's channel.
        Those who had joined are marked removed, as the platform will not let
        them back in; the invitations of those who had not are dropped, so
        they can be invited again. Returns those who had joined."""
        if not external_user_ids:
            return set()
        joined = await session.execute(
            update(ChannelInvitation)
            .where(
                ChannelInvitation.room_id == room_id,
                ChannelInvitation.external_user_id.in_(list(external_user_ids)),
                ChannelInvitation.joined_at.is_not(None),
            )
            .values(removed_at=now)
            .returning(ChannelInvitation.external_user_id)
        )
        had_joined = set(joined.scalars().all())
        await session.execute(
            delete(ChannelInvitation).where(
                ChannelInvitation.room_id == room_id,
                ChannelInvitation.external_user_id.in_(list(external_user_ids)),
                ChannelInvitation.joined_at.is_(None),
                ChannelInvitation.removed_at.is_(None),
            )
        )
        await session.flush()
        return had_joined

    async def mark_removed(
        self,
        session: AsyncSession,
        room_id: str,
        external_user_ids: Collection[str],
        now: datetime,
    ) -> None:
        """Record that Switch took these people out of the room's channel, so
        none of them is invited or let in again. A person removed with no
        invitation on record (joined before Switch kept them) gets one, marked
        removed."""
        if not external_user_ids:
            return
        statement = insert(ChannelInvitation).values(
            [
                {
                    "room_id": room_id,
                    "external_user_id": external_user_id,
                    "expires_at": now,
                    "removed_at": now,
                }
                for external_user_id in external_user_ids
            ]
        )
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=["room_id", "external_user_id"],
                set_={"removed_at": now},
            )
        )
        await session.flush()

    async def forget(
        self, session: AsyncSession, room_id: str, external_user_ids: Collection[str]
    ) -> None:
        """Drop these people's invitations: lapsed ones, once the person has
        been taken out of the room for it."""
        if not external_user_ids:
            return
        await session.execute(
            delete(ChannelInvitation).where(
                ChannelInvitation.room_id == room_id,
                ChannelInvitation.external_user_id.in_(list(external_user_ids)),
                ChannelInvitation.removed_at.is_(None),
            )
        )
        await session.flush()

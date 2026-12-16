"""Which bridged channels have been told they are connected to Switch.

Stateless, like every store here: the caller owns the session and the
transaction, and the bound tenant scopes every read through row-level security.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, and_, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert

from switch_core.db.models import ChannelConnectionNotice, Room

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# A one-to-one conversation with an agent is not told: the person in it chose
# to talk to the agent, and there is nobody else there to warn. A chat a
# person opened with an agent from Switch is the same, though on a platform
# that gives it a private channel its room is a private one.
_UNANNOUNCED_TYPE = "direct"
_OPENED_AS_CHAT = "chat_operation_id"


def _announceable(bridge_id: str) -> ColumnElement[bool]:
    return and_(
        Room.bridge_id == bridge_id,
        Room.external_channel_id.is_not(None),
        Room.archived_at.is_(None),
        func.coalesce(Room.channel_type, "") != _UNANNOUNCED_TYPE,
        or_(
            Room.metadata_.is_(None),
            ~Room.metadata_.has_key(_OPENED_AS_CHAT),
        ),
    )


class ChannelConnectionNoticeStore:
    async def claim(
        self, session: AsyncSession, bridge_id: str, external_channel_id: str
    ) -> bool:
        """Record that `external_channel_id` is being told, if it is owed it.

        True when the caller should post the notice now and commit, or roll
        back if it could not be posted. False when the channel has been told
        already, or no room on the bridge is bound to it in a way that is
        told. A concurrent claim of the same channel waits on this one's
        transaction, so of two processes binding at once only one posts.
        """
        rooms = (
            select(
                Room.tenant_id,
                Room.bridge_id,
                Room.external_channel_id,
            )
            .where(
                _announceable(bridge_id),
                Room.external_channel_id == external_channel_id,
            )
            .limit(1)
        )
        statement = (
            insert(ChannelConnectionNotice)
            .from_select(
                ["tenant_id", "bridge_id", "external_channel_id"],
                rooms,
            )
            .on_conflict_do_nothing(index_elements=["bridge_id", "external_channel_id"])
            .returning(ChannelConnectionNotice.external_channel_id)
        )
        result = await session.execute(statement)
        return result.scalar_one_or_none() is not None

    async def carry(
        self,
        session: AsyncSession,
        *,
        from_bridge_id: str,
        to_bridge_id: str,
        external_channel_id: str,
    ) -> bool:
        """Count a channel told through one bridge as told through another
        that now carries its room: the people in it have read the notice, and
        the room moving between two apps of the same channel shows its
        messages to nobody new. True when it was told and is now counted."""
        told = select(
            ChannelConnectionNotice.tenant_id,
            literal(to_bridge_id),
            ChannelConnectionNotice.external_channel_id,
            ChannelConnectionNotice.posted_at,
            ChannelConnectionNotice.predates_notice,
        ).where(
            ChannelConnectionNotice.bridge_id == from_bridge_id,
            ChannelConnectionNotice.external_channel_id == external_channel_id,
        )
        await session.execute(
            insert(ChannelConnectionNotice)
            .from_select(
                [
                    "tenant_id",
                    "bridge_id",
                    "external_channel_id",
                    "posted_at",
                    "predates_notice",
                ],
                told,
            )
            .on_conflict_do_nothing(index_elements=["bridge_id", "external_channel_id"])
        )
        counted = await session.execute(
            select(ChannelConnectionNotice.external_channel_id).where(
                ChannelConnectionNotice.bridge_id == to_bridge_id,
                ChannelConnectionNotice.external_channel_id == external_channel_id,
            )
        )
        return counted.scalar_one_or_none() is not None

    async def unannounced_channels(
        self, session: AsyncSession, bridge_id: str
    ) -> list[str]:
        """The bridge's channels owed the notice and not yet told it."""
        result = await session.execute(
            select(Room.external_channel_id)
            .outerjoin(
                ChannelConnectionNotice,
                and_(
                    ChannelConnectionNotice.bridge_id == Room.bridge_id,
                    ChannelConnectionNotice.external_channel_id
                    == Room.external_channel_id,
                ),
            )
            .where(
                _announceable(bridge_id),
                ChannelConnectionNotice.external_channel_id.is_(None),
            )
            .distinct()
            .order_by(Room.external_channel_id)
        )
        return [str(channel_id) for channel_id in result.scalars().all()]

    async def get(
        self, session: AsyncSession, bridge_id: str, external_channel_id: str
    ) -> ChannelConnectionNotice | None:
        return await session.get(
            ChannelConnectionNotice, (bridge_id, external_channel_id)
        )

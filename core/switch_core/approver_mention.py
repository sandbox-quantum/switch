"""How an agent's request for a person's approval names that person: by the
account they have confirmed is theirs on the room's platform, written
`@handle` so the platform notifies them, or by their Switch name where they
have confirmed none there (`claimed_handle`). A claim never confirmed isn't
trusted to reach them: it may be someone else's account."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.clients.admin_messages import APPROVER_MENTION_KEY
from switch_core.db.models import RoomReviewer, User, require_tenant_id
from switch_core.db.stores.external_user_store import (
    ExternalUserStore,
    claimed_handle,
)


@dataclass(frozen=True)
class Approver:
    """Who can answer a request: `name` in Switch, and `handle`, their account
    on the room's platform, or None."""

    name: str
    handle: str | None

    @property
    def tagged(self) -> str:
        """How the request's text names them: a mention where they have an
        account on the room's platform, else their name."""
        return self.name if self.handle is None else f"@{self.handle}"

    def content(self) -> dict[str, object]:
        """What rides on the request so Switch Console shows the name where
        the text mentions the handle (`APPROVER_MENTION_KEY`)."""
        if self.handle is None:
            return {}
        return {APPROVER_MENTION_KEY: {"handle": self.handle, "name": self.name}}


async def approver_in(
    session: AsyncSession, user_id: str, name: str, bridge_id: str | None
) -> Approver:
    """The person `user_id`, called `name`, as a request in a room bridged by
    `bridge_id` (None for a room no platform bridges) names them."""
    if bridge_id is None:
        return Approver(name=name, handle=None)
    claimed = await ExternalUserStore().get_verified_by_user(session, user_id)
    return Approver(name=name, handle=claimed_handle(claimed, bridge_id))


async def role_approvers_in(
    session: AsyncSession, room_id: str, role_name: str, bridge_id: str | None
) -> list[Approver]:
    """Every person assigned the room-level reviewer role `role_name` in
    `room_id`, resolved to their verified handle on `bridge_id` when linked."""
    tenant_id = require_tenant_id()
    stmt = (
        select(User.id, User.name)
        .join(
            RoomReviewer,
            RoomReviewer.user_id == User.id,
        )
        .where(
            RoomReviewer.tenant_id == tenant_id,
            RoomReviewer.room_id == room_id,
            RoomReviewer.role_name == role_name,
        )
        .order_by(RoomReviewer.granted_at.asc(), User.id.asc())
    )
    rows = (await session.execute(stmt)).all()
    approvers: list[Approver] = []
    for user_id, name in rows:
        label = name or user_id
        approvers.append(await approver_in(session, user_id, label, bridge_id))
    return approvers

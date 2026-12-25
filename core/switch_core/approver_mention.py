"""How an agent's request for a person's approval names that person: by the
account they have confirmed is theirs on the room's platform, written
`@handle` so the platform notifies them, or by their Switch name where they
have confirmed none there (`claimed_handle`). A claim never confirmed isn't
trusted to reach them: it may be someone else's account.

A room on no messaging app (a Switch Console or web chat room) has no
platform account to tag: there a member of the room is tagged `@name`, with
the mention recorded as a Switch chat's own send records it
(`MENTIONS_KEY`), so the chat draws it as a mention of that person and no
agent of the same name takes it as addressed to it. Someone not in the room
is named in plain text."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.clients.admin_messages import APPROVER_MENTION_KEY
from switch_core.db.stores.external_user_store import (
    ExternalUserStore,
    claimed_handle,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.delivery.addressing import MENTIONS_KEY


@dataclass(frozen=True)
class Approver:
    """Who can answer a request: `name` in Switch, and `handle`, their account
    on the room's platform, or None. `member_id` is their Switch user id when
    the room is on no platform and they are in it, so they are tagged by
    name; None otherwise."""

    name: str
    handle: str | None
    member_id: str | None

    @property
    def tagged(self) -> str:
        """How the request's text names them: a mention where they have an
        account on the room's platform, or are in a room on none, else their
        name."""
        if self.handle is not None:
            return f"@{self.handle}"
        if self.member_id is not None:
            return f"@{self.name}"
        return self.name

    def content(self, body: str) -> dict[str, object]:
        """What rides on the request whose text is `body`: the handle with the
        name, so Switch Console shows the name where the text mentions the
        handle (`APPROVER_MENTION_KEY`); or, for a member of a room on no
        platform, the mention `body` makes of them (`MENTIONS_KEY`, the shape
        `agent_core._member_mentions` builds). That is the last `@name` in
        `body`: Switch's own words tag them after anything an agent wrote."""
        if self.handle is not None:
            return {APPROVER_MENTION_KEY: {"handle": self.handle, "name": self.name}}
        if self.member_id is None:
            return {}
        token = f"@{self.name}"
        at = body.rfind(token)
        if at < 0:
            return {}
        return {
            MENTIONS_KEY: {
                "user_ids": [self.member_id],
                "person_names": [self.name],
                "spans": [
                    {
                        "kind": "user",
                        "id": self.member_id,
                        "offset": len(body[:at].encode("utf-16-le")) // 2,
                        "length": len(token.encode("utf-16-le")) // 2,
                    }
                ],
            }
        }


async def approver_in(
    session: AsyncSession,
    user_id: str,
    name: str,
    bridge_id: str | None,
    *,
    room_id: str,
) -> Approver:
    """The person `user_id`, called `name`, as a request in the room
    `room_id`, bridged by `bridge_id` (None for a room no platform bridges),
    names them."""
    if bridge_id is None:
        members = await RoomStore().member_users_by_room(session, [room_id])
        in_room = any(member == user_id for member, _ in members.get(room_id, []))
        return Approver(name=name, handle=None, member_id=user_id if in_room else None)
    claimed = await ExternalUserStore().get_verified_by_user(session, user_id)
    return Approver(
        name=name, handle=claimed_handle(claimed, bridge_id), member_id=None
    )

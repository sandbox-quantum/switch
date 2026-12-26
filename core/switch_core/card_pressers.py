"""Who may answer a card: the `pressers` an agent names on a card's Actions or
Buttons (`ui_spec.button_pressers`).

The names are resolved to Switch user ids once, when the card is posted, and
stored with it under `UI_PRESSERS_KEY`; every press, in Switch's own chats and
on every messaging app, is checked against those ids before it is recorded.
A name matches a person in the room by their Switch name, or by the name of a
messaging-app account in the room's channel that a Switch user has linked. An
account nobody linked has no Switch user to match, so it cannot answer a card
that names pressers: failing safe is the intent.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.chats import MEMBER_CLIENT_TYPE
from switch_core.db.models import (
    Client,
    ClientRoom,
    ExternalUser,
    ExternalUserClaim,
    User,
)
from switch_core.ui_spec import UI_PRESSERS_KEY, UISpec, button_pressers

#: The code a refused press in Switch's own chats answers with.
CARD_PRESSER_NOT_ALLOWED = "CARD_PRESSER_NOT_ALLOWED"


@dataclass(frozen=True)
class PresserResolution:
    """What a card's `pressers` came to: the content to store with the card
    (empty when it names nobody), and the names that matched nobody in the
    room, in the order the card first gave them."""

    content: dict[str, object] = field(default_factory=dict)
    unmatched: list[str] = field(default_factory=list)


def _key(name: str) -> str:
    return name.strip().removeprefix("@").strip().casefold()


async def _people_by_name(session: AsyncSession, room_id: str) -> dict[str, set[str]]:
    """The Switch user ids each name in the room may stand for, by casefolded
    name: members by their Switch name, and linked messaging-app accounts in
    the room by the account's name and by each linking user's Switch name."""
    by_name: dict[str, set[str]] = {}

    def add(name: str | None, user_id: str) -> None:
        if name:
            by_name.setdefault(_key(name), set()).add(user_id)

    members = await session.execute(
        select(User.id, User.name)
        .join(Client, Client.user_id == User.id)
        .join(ClientRoom, ClientRoom.client_id == Client.id)
        .where(ClientRoom.room_id == room_id, Client.type == MEMBER_CLIENT_TYPE)
    )
    for user_id, name in members.all():
        add(name, user_id)
    linked = await session.execute(
        select(ExternalUser.external_username, User.id, User.name)
        .join(ClientRoom, ClientRoom.client_id == ExternalUser.client_id)
        .join(ExternalUserClaim, ExternalUserClaim.external_user_id == ExternalUser.id)
        .join(User, User.id == ExternalUserClaim.user_id)
        .where(ClientRoom.room_id == room_id)
    )
    for username, user_id, name in linked.all():
        add(username, user_id)
        add(name, user_id)
    return by_name


async def resolve_pressers(
    session: AsyncSession, room_id: str, spec: UISpec
) -> PresserResolution:
    """Resolve the names `spec`'s buttons give as pressers to the Switch user
    ids of the people in room `room_id`. A button whose names all match nobody
    is stored with no ids, so nobody can press it; the names are reported."""
    named = button_pressers(spec)
    if not named:
        return PresserResolution()
    people = await _people_by_name(session, room_id)
    resolved: dict[str, list[str]] = {}
    unmatched: list[str] = []
    for button_id, names in named.items():
        ids: set[str] = set()
        for name in names:
            found = people.get(_key(name))
            if found:
                ids |= found
            elif name not in unmatched:
                unmatched.append(name)
        resolved[button_id] = sorted(ids)
    return PresserResolution(content={UI_PRESSERS_KEY: resolved}, unmatched=unmatched)


def only_they_can_answer(names: list[str]) -> str:
    """What a refused presser is told: who may answer the card."""
    shown = names if len(names) <= 5 else [*names[:5], f"{len(names) - 5} more"]
    who = shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} or {shown[-1]}"
    return f"Only {who} can answer this card."

"""Invite buttons on Switch's own notices.

Two of the notices Switch posts in a bridged channel are about agents a person
may want in the room: the one posted when a channel is linked and no agent is
in its room yet, and the one telling a sender that an agent they tagged is not
in the room. Each carries an offer per agent (`INVITE_OFFERS_KEY` on its room
message), which the bridge draws as an admin card (`PlatformAdapter.admin_card`)
with an Invite button per offer, where the platform draws buttons, and as the
notice alone where it does not: the notice says how to invite by typing.

The card is not stored with the notice, only the offers it is drawn from
(`invite_card`), so a surface that draws a message's own card, such as Switch
Console's chats, shows no button it cannot act on.

A press is the presser typing `!invite-agent` for that agent: the same rule
decides whether they may (`room_invites.chat_invite_refusal`), and the agent is
added the same way. An offer on the second notice also names the message that
tagged the agent, and the agent is handed that message once it is in, so it
answers what it was asked rather than waiting to be asked again. After a press
the notice is drawn again from who is in the room now (`invite_notice_text`),
so what it shows never depends on which process drew it last.

The welcome's suggestions start simple: the agents whoever added Switch could
invite themselves, their own first, each most recently active first.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from switch_core.addressing import can_address, parse_policy
from switch_core.agent_display_name import defuse_label_markup
from switch_core.db.models import Agent, AgentSession
from switch_core.ui_spec import (
    UI_POSITION_PREFIX,
    UISpec,
    parse_ui_spec,
    pressed_button,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

# Where an admin notice's room row keeps its offers, so the bridge relaying it
# draws them and a press can find the agent and the message an offer names.
INVITE_OFFERS_KEY = "com.switch.invite_offers"

# How many agents the welcome suggests. A row of buttons, not a directory.
MAX_SUGGESTED_INVITES = 3

# How many absent agents one notice offers to invite. A message tagging more
# than this many absent agents is rare, and the notice still names them all.
MAX_NOTICE_INVITES = 5

# A button is one line on a phone; the agent's name is cut to fit.
_MAX_BUTTON_NAME = 40

# An Invite button's id is this and the offer's place among the notice's
# offers, which never changes however the notice is drawn again.
_BUTTON_PREFIX = "invite-"


@dataclass(frozen=True)
class InviteOffer:
    """One agent a notice offers to invite.

    `agent_label` is how a person knows the agent: its display name, or its
    name when it has none. `message_id` is the room message the agent is
    handed once it is in, or None when there is none to hand (the welcome).
    """

    agent_id: str
    agent_label: str
    message_id: str | None

    @property
    def button_label(self) -> str:
        name = self.agent_label
        if len(name) > _MAX_BUTTON_NAME:
            name = name[: _MAX_BUTTON_NAME - 1].rstrip() + "…"
        return f"Invite {name}"


def offer_for(agent: Agent, *, message_id: str | None) -> InviteOffer:
    return InviteOffer(
        agent_id=agent.id,
        agent_label=agent.display_name or agent.name,
        message_id=message_id,
    )


def invite_offers_content(offers: Sequence[InviteOffer]) -> dict[str, object]:
    """The offers as an admin notice's room row carries them."""
    return {
        INVITE_OFFERS_KEY: [
            {
                "agent_id": offer.agent_id,
                "agent_label": offer.agent_label,
                "message_id": offer.message_id,
            }
            for offer in offers
        ]
    }


def invite_offers_in(content: Mapping[str, object]) -> list[InviteOffer]:
    """The offers a room row carries, or none. Read as strictly as written:
    an entry missing its agent or label is not an offer."""
    raw = content.get(INVITE_OFFERS_KEY)
    if not isinstance(raw, list):
        return []
    offers: list[InviteOffer] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        agent_id = entry.get("agent_id")
        label = entry.get("agent_label")
        message_id = entry.get("message_id")
        if not isinstance(agent_id, str) or not agent_id:
            continue
        if not isinstance(label, str) or not label:
            continue
        offers.append(
            InviteOffer(
                agent_id=agent_id,
                agent_label=label,
                message_id=message_id if isinstance(message_id, str) else None,
            )
        )
    return offers


def invite_card(
    offers: Sequence[InviteOffer], in_room: Collection[str]
) -> UISpec | None:
    """The card under a notice: an Invite button for each offer whose agent
    (by id) is not in `in_room`, or None when every offered agent is in.

    Each button carries the offer's agent as its value and its place among
    the offers in its id, so a press names the same offer however many
    buttons the notice shows by then."""
    open_offers = [
        (index, offer)
        for index, offer in enumerate(offers)
        if offer.agent_id not in in_room
    ]
    if not open_offers:
        return None
    buttons = {
        f"{_BUTTON_PREFIX}{index}": {
            "type": "Button",
            "props": {
                "id": f"{_BUTTON_PREFIX}{index}",
                "label": offer.button_label,
                "value": offer.agent_id,
            },
            "children": [],
        }
        for index, offer in open_offers
    }
    return parse_ui_spec(
        {
            "root": "card",
            "elements": {
                "card": {"type": "Card", "props": {}, "children": ["actions"]},
                "actions": {
                    "type": "Actions",
                    "props": {},
                    "children": list(buttons),
                },
                **buttons,
            },
        }
    )


def invite_notice_text(
    body: str, offers: Sequence[InviteOffer], in_room: Collection[str]
) -> str:
    """A notice's text with a line for each offered agent already in the
    room, in place of its button."""
    lines = [
        f"✅ {defuse_label_markup(offer.agent_label)} is in the room"
        for offer in offers
        if offer.agent_id in in_room
    ]
    return "\n\n".join([body, "\n".join(lines)]) if lines else body


def pressed_offer(
    offers: Sequence[InviteOffer], action_id: str, value: str
) -> InviteOffer | None:
    """The offer an Invite press names, or None when it names none of
    `offers`: a button the notice never drew, or one named by its position,
    which a notice drawn again with fewer buttons no longer means."""
    if action_id.startswith(UI_POSITION_PREFIX):
        return None
    card = invite_card(offers, ())
    button = pressed_button(card, action_id, value) if card is not None else None
    if button is None:
        return None
    offer = offers[int(button.id.removeprefix(_BUTTON_PREFIX))]
    return offer if offer.agent_id == button.value else None


async def suggested_invites(
    session: AsyncSession,
    *,
    room_id: str,
    sender_id: str | None,
    claimant_ids: list[str],
) -> list[InviteOffer]:
    """The agents to suggest in a new room's welcome, at most
    `MAX_SUGGESTED_INVITES`: the ones the person who added Switch could
    invite themselves, so no button they press is refused.

    That is the agents whose addressing policy admits that person, judged as
    a message from their chat account is (`AddressingResolver.permitted`):
    `sender_id` is the account's `ExternalUser` id, and `claimant_ids` the
    Switch users who linked it. Agents those users own come first, then the
    rest, each most recently active first. With nobody known (`sender_id`
    None) it is the agents open to anyone. Subagents and suspended agents are
    never suggested.

    `session` is bound to the room's tenant.
    """
    last_seen = (
        select(AgentSession.agent_id, func.max(AgentSession.last_seen_at).label("seen"))
        .group_by(AgentSession.agent_id)
        .subquery()
    )
    rows = (
        await session.execute(
            select(Agent, last_seen.c.seen)
            .outerjoin(last_seen, last_seen.c.agent_id == Agent.id)
            .where(Agent.parent_agent_id.is_(None), Agent.suspended_at.is_(None))
        )
    ).all()
    candidates: list[tuple[Agent, datetime | None]] = [
        (agent, seen)
        for agent, seen in rows
        if parse_policy(agent.addressing_policy).is_open()
        or (
            sender_id is not None
            and can_address(
                parse_policy(agent.addressing_policy),
                room_id=room_id,
                group_id=None,
                sender_kind="user",
                sender_id=sender_id,
                sender_user_ids=claimant_ids,
                sender_owner_user_id=None,
                owner_user_id=agent.owner_id,
            )
        )
    ]

    def order(candidate: tuple[Agent, datetime | None]) -> tuple[bool, float, str]:
        agent, seen = candidate
        own = agent.owner_id is not None and agent.owner_id in claimant_ids
        return (not own, -seen.timestamp() if seen is not None else 0.0, agent.name)

    candidates.sort(key=order)
    return [
        offer_for(agent, message_id=None)
        for agent, _ in candidates[:MAX_SUGGESTED_INVITES]
    ]

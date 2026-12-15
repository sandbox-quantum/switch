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

The welcome's suggestions are the agents whoever added Switch could invite
themselves and could use now: their own first, each most recently used first,
and none that nobody has used for a month (`suggested_invites`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast

from sqlalchemy import func, or_, select

from switch_core.addressing import can_address, parse_policy
from switch_core.agent_display_name import defuse_label_markup
from switch_core.clients.admin_messages import AUTO_REPLY_FLAG, SAID_FOR_AGENT_FLAG
from switch_core.db.models import (
    Agent,
    AgentController,
    AgentDefinition,
    AgentSessionActivityItem,
    Client,
    Message,
)
from switch_core.db.stores.session_activity_store import TURN_ITEM_ID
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

# An agent the welcome suggests was used this recently, or made this recently:
# a button for an agent nobody has used in months is not one anyone presses.
RECENTLY_USED = timedelta(days=30)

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
    tenant_id: str,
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
    rest, each most recently used first (`_last_used`), an agent never used
    by when it was made. One neither used nor made within `RECENTLY_USED` is
    not suggested. With nobody known (`sender_id` None) it is the agents open
    to anyone.

    Never suggested: subagents, suspended agents, and a managed agent that
    cannot answer: stopped by its owner, placed on no machine (its machine was
    removed), or placed on one whose controller is revoked. A revoked
    controller runs nothing until its owner enrols the machine again or, for
    an operator's pause or an admin's turn-off, that block is lifted; a cloud
    machine that is only asleep is not revoked, and a message wakes it.

    `tenant_id` is the room's workspace. `session` is bound to it too, but
    every query names it as well rather than leaning on row-level security,
    which is a backstop that a privileged connection skips.
    """
    since = datetime.now(UTC) - RECENTLY_USED
    cannot_answer = (
        select(AgentDefinition.id)
        .outerjoin(
            AgentController,
            (AgentController.tenant_id == AgentDefinition.tenant_id)
            & (AgentController.id == AgentDefinition.controller_id),
        )
        .where(
            AgentDefinition.tenant_id == Agent.tenant_id,
            AgentDefinition.agent_id == Agent.id,
            or_(
                AgentDefinition.desired_state == "stopped",
                AgentDefinition.controller_id.is_(None),
                AgentController.revoked_at.is_not(None),
            ),
        )
        .exists()
    )
    rows = (
        await session.execute(
            select(Agent, Client.transport_user_id)
            .join(
                Client,
                (Client.tenant_id == Agent.tenant_id) & (Client.id == Agent.client_id),
            )
            .where(
                Agent.tenant_id == tenant_id,
                Agent.parent_agent_id.is_(None),
                Agent.suspended_at.is_(None),
                ~cannot_answer,
            )
        )
    ).all()
    candidates: dict[str, tuple[Agent, str]] = {
        agent.id: (agent, transport_user_id)
        for agent, transport_user_id in rows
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
    }
    used = await _last_used(session, tenant_id, candidates, since)
    recent: list[tuple[Agent, datetime]] = []
    for agent_id, (agent, _) in candidates.items():
        last = used.get(agent_id, cast(datetime, agent.created_at))
        if last >= since:
            recent.append((agent, last))

    def order(candidate: tuple[Agent, datetime]) -> tuple[bool, float, str]:
        agent, last = candidate
        own = agent.owner_id is not None and agent.owner_id in claimant_ids
        return (not own, -last.timestamp(), agent.name)

    recent.sort(key=order)
    return [
        offer_for(agent, message_id=None) for agent, _ in recent[:MAX_SUGGESTED_INVITES]
    ]


async def _last_used(
    session: AsyncSession,
    tenant_id: str,
    agents: Mapping[str, tuple[Agent, str]],
    since: datetime,
) -> dict[str, datetime]:
    """When each of `agents` (by id, with its transport user id) was last used
    in `tenant_id` since `since`, for those that were: the later of the last message it
    posted in any room and the last turn its sessions ran. A turn counts
    because one asked in Switch Console's session view answers there, never
    in a room.

    Not what Switch said in the agent's name (its greeting, a command's
    answer, the notice that it is offline): an agent that only ever had
    those said for it was never used. Turns are kept a week
    (`ACTIVITY_RETENTION`), so further back the messages alone decide, and
    only those the workspace still keeps: with a retention window shorter
    than `RECENTLY_USED`, an agent last used before it reads as unused."""
    if not agents:
        return {}
    agent_by_sender = {sender: agent.id for agent, sender in agents.values()}
    posted = await session.execute(
        select(Message.sender_id, func.max(Message.sent_at))
        .where(
            Message.tenant_id == tenant_id,
            Message.sender_id.in_(list(agent_by_sender)),
            Message.sent_at >= since,
            Message.event_type == "m.room.message",
            ~Message.content.has_key(SAID_FOR_AGENT_FLAG),
            ~Message.content.has_key(AUTO_REPLY_FLAG),
        )
        .group_by(Message.sender_id)
    )
    worked = await session.execute(
        select(
            AgentSessionActivityItem.agent_id,
            func.max(AgentSessionActivityItem.occurred_at),
        )
        .where(
            AgentSessionActivityItem.tenant_id == tenant_id,
            AgentSessionActivityItem.agent_id.in_(list(agents)),
            AgentSessionActivityItem.item_id == TURN_ITEM_ID,
            AgentSessionActivityItem.occurred_at >= since,
        )
        .group_by(AgentSessionActivityItem.agent_id)
    )
    used: dict[str, datetime] = {}
    for agent_id, at in [
        *((agent_by_sender[sender], at) for sender, at in posted.tuples()),
        *worked.tuples(),
    ]:
        used[agent_id] = max(used[agent_id], at) if agent_id in used else at
    return used

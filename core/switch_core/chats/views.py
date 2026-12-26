"""What Switch Console is shown of a chat: summaries, messages and members.

Assembled from the database alone, so the HTTP routes and the event stream
describe a room in exactly the same terms.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel
from sqlalchemy import and_, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from switch_core.agent_runs import TRACE_OPENING
from switch_core.chats import MEMBER_CLIENT_TYPE, room_kind_of
from switch_core.clients.admin_messages import (
    ADMIN_MARKER,
    AGENT_CHANGE_KEY,
    AGENT_CHANGE_SETTLED_KEY,
    APPROVER_MENTION_KEY,
    SECRET_REQUEST_KEY,
    SECRET_REQUEST_STATE_KEY,
    named_as_a_word,
    platform_on_behalf_of,
    platform_replies_in_channel,
)
from switch_core.clients.mentions import mention_regex
from switch_core.db.models import (
    Agent,
    AgentDefinition,
    BridgeMessageMap,
    CardAnswer,
    ChatRead,
    Client,
    CollaborationBridge,
    Message,
    Room,
    User,
    room_agents,
)
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.delivery.addressing import (
    MENTIONS_KEY,
    addressable_text,
    named_agents,
)
from switch_core.events import typed_command
from switch_core.providers.registry import agent_providers
from switch_core.ui_spec import (
    UI_CONTENT_KEY,
    UI_PRESS_KEY,
    UISpecError,
    answerer_name,
    parse_ui_spec,
)

logger = logging.getLogger(__name__)

MESSAGE_EVENT_TYPE = "m.room.message"
COMMAND_EVENT_TYPE = "com.switch.command"
# A room command (`!reset @agent`) is shown, as a system line, so its threaded acknowledgement has a visible root.
SHOWN_EVENT_TYPES = (MESSAGE_EVENT_TYPE, COMMAND_EVENT_TYPE)
PREVIEW_CHARS = 140

_MESSAGE_STORE = MessageStore()
_ROOM_STORE = RoomStore()


def _provider(agent: Agent, defined: object) -> str | None:
    """The provider an agent runs on: its managed definition's, else its registration's."""
    if isinstance(defined, str):
        return defined
    metadata = agent.metadata_ if isinstance(agent.metadata_, dict) else {}
    known = metadata.get("known_agent_type")
    if not isinstance(known, str):
        return None
    return next((p.id for p in agent_providers() if p.known_agent_type == known), None)


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class ChatAgent(CamelModel):
    id: str
    name: str
    display_name: str | None
    icon_url: str | None
    provider: str | None
    # The name the agent also answers to in this room, if any.
    alias: str | None
    owner_name: str | None
    owned_by_viewer: bool


class ChatLastMessage(CamelModel):
    seq: int
    sent_at: str
    preview: str
    sender_name: str


class ChatSummary(CamelModel):
    room_id: str
    name: str
    channel_type: str
    bridge_type: str | None
    channel_name: str | None
    agents: list[ChatAgent]
    can_manage: bool
    # Whether the viewer may add agents and people: anyone in the room may.
    can_add_members: bool
    # The viewer owns one of the agents, which keeps them in the room.
    owns_agent: bool
    # The people in the room, sorted, so any membership change re-sends the summary.
    member_count: int
    member_user_ids: list[str]
    # Shown messages past the viewer's read position, less their own.
    unread_count: int
    last_message: ChatLastMessage | None
    # The client app's own kind of room (`ROOM_KIND_KEY`); None for a chat.
    room_kind: str | None


class ChatSender(CamelModel):
    client_id: str
    name: str
    kind: str
    agent_id: str | None
    user_id: str | None


class ChatAttachment(CamelModel):
    uri: str
    filename: str
    mimetype: str
    size: int
    msgtype: str


class ChatKickoff(CamelModel):
    """A template's kickoff: the request Switch posts for whoever ran the
    template, so Switch Console can show it as theirs rather than as one of
    Switch's own notices.

    ``agent_id`` is set when an agent ran it (switch-buddy, say), and ``name``
    is then the agent's name; otherwise ``name`` is the person's.
    ``agent_note`` is the run history appended for the agents, split off the
    body so a person need not read it.
    """

    name: str
    agent_id: str | None
    user_id: str
    agent_note: str | None
    # The agent's own label and picture, so the kickoff looks like it even
    # when the agent is not in the room (switch-buddy rarely is).
    display_name: str | None = None
    icon_url: str | None = None


class ChatAgentChange(CamelModel):
    """On Switch's notice asking an owner to confirm a change an agent asked
    for: what its buttons send, `!agent-change <agent_name> confirm|drop|again
    <nonce>`, the notice as drawn with buttons (`text`), who may answer it
    (`owner_name`, and their Switch user id), and when it expires (epoch
    seconds)."""

    agent_name: str
    nonce: str
    text: str
    owner_name: str
    expires_at: int
    owner_id: str | None = None


class ChatAgentChangeSettled(CamelModel):
    """On Switch's answer that moved such a notice on: which one, the state
    it is in now (waiting, expired, or how it ended), the notice as it now
    reads, and, waiting again, when it expires."""

    notice_id: str
    state: str
    text: str
    expires_at: int | None


class ChatSecretRequest(CamelModel):
    """On Switch's notice that an agent asked its owner for a secret, and on
    the one telling the agent the answer: which request, which agent (None on
    a notice from before Switch said), `asked` or how it was answered, and,
    asked, when it lapses. Never the name or the purpose."""

    request_id: str
    agent_id: str | None
    state: Literal["asked", "granted", "declined"]
    expires_at: str | None


class ChatCardAnswer(CamelModel):
    """Who answered an agent's card, and the label of the button they pressed."""

    by: str
    label: str


class ChatCardPress(CamelModel):
    """On a person's press of a button on an agent's card: the card's message
    (`card_id`), and the button's id and label."""

    card_id: str
    action: str
    label: str


# Who answered a card when their account is gone.
FORMER_ANSWERER = "a former member"


class ChatMessage(CamelModel):
    message_id: str
    seq: int
    room_id: str
    sent_at: str
    sender: ChatSender
    source: str
    body: str
    format: str | None
    thread_root_id: str | None
    attachments: list[ChatAttachment]
    client_txn: str | None
    # The room's agents the body names by @name or @alias. Display only: who
    # a message addresses is each agent's own decision.
    named_agent_ids: list[str]
    # The people the sender named (`mentionUserIds`); they address no agent.
    named_user_ids: list[str]
    mentions: list[ChatMention]
    # Of a thread's root; 0 and None on a reply and on a message with none.
    thread_reply_count: int
    thread_last_reply_seq: int | None
    # Set on a template kickoff's request; None on everything else.
    kickoff: ChatKickoff | None = None
    agent_change: ChatAgentChange | None = None
    agent_change_settled: ChatAgentChangeSettled | None = None
    secret_request: ChatSecretRequest | None = None
    # On an agent's message carrying a card: its spec, validated again
    # (`parse_ui_spec`), and once a press answered it, who and with what.
    ui: dict[str, Any] | None = None
    ui_answer: ChatCardAnswer | None = None
    # On the message a press became.
    ui_press: ChatCardPress | None = None


class ChatMention(CamelModel):
    """Where a message names an agent or a person: `offset` and `length` in
    UTF-16 code units of its body, as JavaScript strings count."""

    kind: Literal["agent", "user"]
    id: str
    offset: int
    length: int


class ChatMember(CamelModel):
    user_id: str
    name: str
    is_owner: bool


def _iso(value: object) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


async def _bridge(session: AsyncSession, room: Room) -> CollaborationBridge | None:
    if room.bridge_id is None:
        return None
    return await session.get(CollaborationBridge, room.bridge_id)


async def chat_summary(
    session: AsyncSession, room: Room, *, viewer_id: str, can_manage: bool
) -> ChatSummary:
    [summary] = await chat_summaries(
        session, [room], viewer_id=viewer_id, can_manage={room.id: can_manage}
    )
    return summary


async def chat_summaries(
    session: AsyncSession,
    rooms: Sequence[Room],
    *,
    viewer_id: str,
    can_manage: Mapping[str, bool],
) -> list[ChatSummary]:
    """The rooms' summaries for the viewer, in the order given, read with one
    query per kind of fact (agents, providers, bridges, people, unread counts,
    last messages) whatever the number of rooms."""
    if not rooms:
        return []
    room_ids = [room.id for room in rooms]
    agent_rows: dict[str, list[tuple[Agent, str | None, str | None]]] = {}
    for room_id, agent, alias, owner_name in await session.execute(
        select(room_agents.c.room_id, Agent, room_agents.c.alias, User.name)
        .join(room_agents, room_agents.c.agent_id == Agent.id)
        .outerjoin(User, User.id == Agent.owner_id)
        .where(room_agents.c.room_id.in_(room_ids))
        .order_by(Agent.name)
    ):
        agent_rows.setdefault(room_id, []).append((agent, alias, owner_name))
    agent_ids = {agent.id for rows in agent_rows.values() for agent, _, _ in rows}
    providers = (
        {
            definition.agent_id: definition.definition.get("provider")
            for definition in (
                await session.execute(
                    select(AgentDefinition).where(
                        AgentDefinition.agent_id.in_(agent_ids)
                    )
                )
            ).scalars()
        }
        if agent_ids
        else {}
    )
    bridge_ids = {room.bridge_id for room in rooms if room.bridge_id is not None}
    bridges = (
        {
            bridge.id: bridge
            for bridge in (
                await session.execute(
                    select(CollaborationBridge).where(
                        CollaborationBridge.id.in_(bridge_ids)
                    )
                )
            ).scalars()
        }
        if bridge_ids
        else {}
    )
    members = await _ROOM_STORE.member_users_by_room(session, room_ids)
    viewer_client = (
        select(Client.id)
        .where(Client.user_id == viewer_id, Client.type == MEMBER_CLIENT_TYPE)
        .scalar_subquery()
    )
    unread: dict[str, int] = {}
    for room_id, count in await session.execute(
        select(Message.room_id, func.count())
        .select_from(Message)
        .outerjoin(
            ChatRead,
            and_(
                ChatRead.room_id == Message.room_id,
                ChatRead.user_id == viewer_id,
            ),
        )
        .where(
            Message.room_id.in_(room_ids),
            Message.event_type.in_(SHOWN_EVENT_TYPES),
            Message.seq > func.coalesce(ChatRead.read_through_seq, 0),
            Message.sender_client_id.is_distinct_from(viewer_client),
        )
        .group_by(Message.room_id)
    ):
        unread[room_id] = count
    # Per room, back along (room_id, seq) to its newest shown message only.
    last_shown = (
        select(Message)
        .where(
            Message.room_id == Room.id,
            Message.event_type.in_(SHOWN_EVENT_TYPES),
        )
        .order_by(Message.seq.desc())
        .limit(1)
        .lateral()
    )
    last_messages = {
        message.room_id: message
        for message in (
            await session.execute(
                select(aliased(Message, last_shown))
                .select_from(Room)
                .join(last_shown, true())
                .where(Room.id.in_(room_ids))
            )
        ).scalars()
    }
    summaries: list[ChatSummary] = []
    for room in rooms:
        rows = agent_rows.get(room.id, [])
        bridge = bridges.get(room.bridge_id) if room.bridge_id else None
        channel_name: str | None = None
        if bridge is not None and room.external_channel_id is not None:
            prefix = f"{bridge.display_name}: "
            channel_name = (
                room.name[len(prefix) :] if room.name.startswith(prefix) else room.name
            )
        member_user_ids = sorted(user_id for user_id, _ in members.get(room.id, []))
        last = last_messages.get(room.id)
        summaries.append(
            ChatSummary(
                room_id=room.id,
                name=room.name,
                channel_type=room.channel_type or "channel_public",
                bridge_type=bridge.type if bridge is not None else None,
                channel_name=channel_name,
                agents=[
                    ChatAgent(
                        id=agent.id,
                        name=agent.name,
                        display_name=agent.display_name,
                        icon_url=agent.icon_url,
                        provider=_provider(agent, providers.get(agent.id)),
                        alias=alias,
                        owner_name=owner_name,
                        owned_by_viewer=agent.owner_id == viewer_id,
                    )
                    for agent, alias, owner_name in rows
                ],
                can_manage=can_manage[room.id],
                can_add_members=can_manage[room.id] or viewer_id in member_user_ids,
                owns_agent=any(agent.owner_id == viewer_id for agent, _, _ in rows),
                member_count=len(member_user_ids),
                member_user_ids=member_user_ids,
                unread_count=unread.get(room.id, 0),
                last_message=(
                    ChatLastMessage(
                        seq=last.seq,
                        sent_at=_iso(last.sent_at),
                        preview=(last.body or _command_text(last))[:PREVIEW_CHARS],
                        sender_name=last.sender_name or "",
                    )
                    if last is not None
                    else None
                ),
                room_kind=room_kind_of(room),
            )
        )
    return summaries


_COMMAND_LINES = {
    "reset": "Context reset requested for {agent}",
    "compact": "Compaction requested for {agent}",
    "interrupt": "Stop requested for {agent}",
    "retry": "Retry requested for {agent}",
}


# The command an agent-change notice's buttons send, `!agent-change <agent>
# <action> <nonce>` (`agent_change_requests.CONFIRM_COMMAND`, which imports this
# module), and how a press of each reads: the nonce is the notice's own, for
# Switch to check, not for a person to read. Typed without one, it reads as typed.
_AGENT_CHANGE_COMMAND = "agent-change"
_AGENT_CHANGE_PRESSES = {
    "confirm": "Approved the change to {agent}",
    "drop": "Dropped the change to {agent}",
    "again": "Asked again for the change to {agent}",
}


def _agent_change_press(message: Message) -> str | None:
    """How a person's press of a button under an agent-change notice reads, or
    None for any other row. It stays theirs, as the command they typed would."""
    content = message.content or {}
    args = content.get("args")
    parts = args.split() if isinstance(args, str) else []
    if (
        message.event_type != COMMAND_EVENT_TYPE
        or content.get("command") != _AGENT_CHANGE_COMMAND
        or len(parts) != 3
    ):
        return None
    line = _AGENT_CHANGE_PRESSES.get(parts[1].lower())
    return None if line is None else line.format(agent=parts[0].lstrip("@"))


# What a press asks to do, for the refusal a press by anyone but the owner gets.
_AGENT_CHANGE_REFUSED = {
    "confirm": "approve",
    "drop": "drop",
    "again": "ask again for",
}


async def agent_change_press_refusal(
    session: AsyncSession, room_id: str, user_id: str, command: str, args: str
) -> str | None:
    """Why `user_id` may not press a button on an agent-change notice in the
    room, which is a typed `!agent-change <agent> <action> <nonce>`: only the
    owner the notice names may, as only the people a card names may press
    it. None for anything else, the owner's press, or a nonce no notice here
    carries, which the command itself answers."""
    parts = args.split()
    if command != _AGENT_CHANGE_COMMAND or len(parts) != 3:
        return None
    what = _AGENT_CHANGE_REFUSED.get(parts[1].lower())
    if what is None:
        return None
    notice = await session.scalar(
        select(Message.content)
        .where(
            Message.room_id == room_id,
            Message.content[AGENT_CHANGE_KEY]["nonce"].astext == parts[2],
            Message.content.has_key(ADMIN_MARKER),
        )
        .order_by(Message.seq.desc())
        .limit(1)
    )
    change = (notice or {}).get(AGENT_CHANGE_KEY)
    if not isinstance(change, dict) or change.get("owner_id") in (None, user_id):
        return None
    owner = change.get("owner")
    named = owner if isinstance(owner, str) and owner else "the agent's owner"
    return f"Only {named} can {what} this."


def _command_text(message: Message) -> str:
    if message.event_type != COMMAND_EVENT_TYPE:
        return ""
    command = message.content.get("command")
    args = message.content.get("args")
    text_args = args if isinstance(args, str) else ""
    target = text_args.split()[0] if text_args.split() else ""
    line = _COMMAND_LINES.get(command) if isinstance(command, str) else None
    if line is not None and target.startswith("@"):
        text = line.format(agent=target[1:])
    elif line is not None and "@" not in text_args:
        # Without an `@` the command addresses every agent in the room.
        text = line.format(agent="everyone")
    else:
        return typed_command(str(command), text_args)
    return f"{text} by {message.sender_name}" if message.sender_name else text


async def chat_messages(
    session: AsyncSession, room: Room, messages: Sequence[Message]
) -> list[ChatMessage]:
    """`messages` as Switch Console renders them, in the order given.

    Only conversation is shown: a row of any other event type is skipped.
    """
    shown = [m for m in messages if m.event_type in SHOWN_EVENT_TYPES]
    client_ids = {m.sender_client_id for m in shown if m.sender_client_id}
    clients = {
        client.id: client
        for client in (
            await session.execute(select(Client).where(Client.id.in_(client_ids)))
        ).scalars()
    }
    agents = {
        agent.client_id: agent
        for agent in (
            await session.execute(select(Agent).where(Agent.client_id.in_(client_ids)))
        ).scalars()
    }
    bridge = await _bridge(session, room)
    attachments = await _MESSAGE_STORE.attachments_for(session, [m.id for m in shown])
    names: dict[str, str] = {}
    aliases: dict[str, str] = {}
    for agent_id, name, alias in await session.execute(
        select(Agent.id, Agent.name, room_agents.c.alias)
        .join(room_agents, room_agents.c.agent_id == Agent.id)
        .where(room_agents.c.room_id == room.id)
    ):
        names[agent_id] = name
        if alias:
            aliases[agent_id] = alias
    roots = [m.transport_event_id for m in shown if m.thread_root_event_id is None]
    threads: dict[str, tuple[int, int]] = {}
    if roots:
        for root, count, last in await session.execute(
            select(Message.thread_root_event_id, func.count(), func.max(Message.seq))
            .where(
                Message.room_id == room.id,
                Message.thread_root_event_id.in_(roots),
                Message.event_type.in_(SHOWN_EVENT_TYPES),
            )
            .group_by(Message.thread_root_event_id)
        ):
            threads[root] = (count, last)
    kickoffs = {
        message.id: kickoff
        for message in shown
        if (kickoff := _kickoff(message)) is not None
    }
    runners = {k.agent_id for k in kickoffs.values() if k.agent_id is not None}
    if runners:
        for agent_id, display_name, icon_url in await session.execute(
            select(Agent.id, Agent.display_name, Agent.icon_url).where(
                Agent.id.in_(runners)
            )
        ):
            for kickoff in kickoffs.values():
                if kickoff.agent_id == agent_id:
                    kickoff.display_name = display_name
                    kickoff.icon_url = icon_url
    cards = {
        message.id: card
        for message in shown
        if message.sender_client_id in agents and (card := _card(message)) is not None
    }
    answers = await card_answers(session, [m for m in shown if m.id in cards])
    out: list[ChatMessage] = []
    for message in shown:
        client = clients.get(message.sender_client_id or "")
        agent = agents.get(message.sender_client_id or "")
        if message.event_type == COMMAND_EVENT_TYPE and (
            # A command a person typed (`!set-alias @helper @h`) is theirs, as
            # it is on the platform they typed it on. One Switch words for
            # itself ("Stop requested for helper by alice") stays its line.
            client is None
            or client.type not in (MEMBER_CLIENT_TYPE, "user")
            or not _command_text(message).startswith("!")
        ):
            kind, source = "system", "switch"
        elif agent is not None:
            kind, source = "agent", "switch"
        elif client is not None and client.type == MEMBER_CLIENT_TYPE:
            kind, source = "human", "console"
        elif client is not None and client.type == "user":
            kind, source = "human", bridge.type if bridge is not None else "switch"
        else:
            kind, source = "system", "switch"
        format_ = message.content.get("format")
        thread = threads.get(message.transport_event_id)
        body = message.body or _command_text(message)
        if kind == "system":
            body = _approver_named(body, message)
        elif kind == "human":
            body = _agent_change_press(message) or body
        kickoff = kickoffs.get(message.id) if kind == "system" else None
        if kickoff is not None and kickoff.agent_note is not None:
            body = body.split(TRACE_OPENING, 1)[0].rstrip()
        mentions = _mentions(message)
        if kind == "system" and kickoff is None:
            byline = _byline(body, message)
            if byline:
                body = f"{byline}{body}"
                shift = _utf16_length(byline)
                mentions = [
                    span.model_copy(update={"offset": span.offset + shift})
                    for span in mentions
                ]
        out.append(
            ChatMessage(
                message_id=message.transport_event_id,
                seq=message.seq,
                room_id=room.id,
                sent_at=_iso(message.sent_at),
                sender=ChatSender(
                    client_id=message.sender_client_id or "",
                    name=message.sender_name
                    or (client.display_name if client is not None else ""),
                    kind=kind,
                    agent_id=agent.id if agent is not None else None,
                    user_id=client.user_id if client is not None else None,
                ),
                source=source,
                body=body,
                format=format_ if isinstance(format_, str) else None,
                thread_root_id=message.thread_root_event_id,
                attachments=[
                    ChatAttachment(
                        uri=attachment.uri,
                        filename=attachment.filename or "",
                        mimetype=attachment.mimetype or "application/octet-stream",
                        size=attachment.size or 0,
                        msgtype=message.msgtype or "m.file",
                    )
                    for attachment in attachments.get(message.id, [])
                ],
                client_txn=message.client_txn_id,
                named_agent_ids=named_agents(
                    names,
                    aliases,
                    addressable_text(message.body or "", message.content),
                ),
                named_user_ids=_named_user_ids(message),
                mentions=mentions,
                thread_reply_count=thread[0] if thread is not None else 0,
                thread_last_reply_seq=thread[1] if thread is not None else None,
                kickoff=kickoff,
                agent_change=_agent_change(message) if kind == "system" else None,
                agent_change_settled=(
                    _agent_change_settled(message) if kind == "system" else None
                ),
                secret_request=(_secret_request(message) if kind == "system" else None),
                ui=cards.get(message.id) if kind == "agent" else None,
                ui_answer=answers.get(message.id) if kind == "agent" else None,
                ui_press=_card_press(message) if kind == "human" else None,
            )
        )
    return out


def _card(message: Message) -> dict[str, Any] | None:
    """The card a message carries, as the chat UI draws it: the spec validated
    again, since it was stored. One that no longer parses is left out, the
    body standing alone, as a bridge leaves it."""
    if message.event_type != MESSAGE_EVENT_TYPE or UI_CONTENT_KEY not in (
        message.content or {}
    ):
        return None
    try:
        spec = parse_ui_spec(message.content[UI_CONTENT_KEY])
    except UISpecError as error:
        logger.warning(
            "Not drawing the card on message %s in room %s: its spec no longer "
            "parses: %s",
            message.transport_event_id,
            message.room_id,
            error,
        )
        return None
    return spec.model_dump(mode="json", exclude_none=True)


async def card_answers(
    session: AsyncSession, cards: Sequence[Message]
) -> dict[str, ChatCardAnswer]:
    """The answer each card has, by its message's row id: pressed in Switch's
    own chats (`CardAnswer`), or else on a messaging app the room is bridged
    to (`BridgeMessageMap.card_answer`), its first answer there."""
    if not cards:
        return {}
    answers: dict[str, ChatCardAnswer] = {}
    for card_id, name, label in await session.execute(
        select(CardAnswer.card_message_id, User.name, CardAnswer.label)
        .outerjoin(User, User.id == CardAnswer.answered_by_user_id)
        .where(CardAnswer.card_message_id.in_([card.id for card in cards]))
    ):
        answers[card_id] = ChatCardAnswer(
            by=answerer_name(name) if name else FORMER_ANSWERER, label=label
        )
    by_event = {
        card.transport_event_id: card.id for card in cards if card.id not in answers
    }
    if by_event:
        for event_id, answer in await session.execute(
            select(BridgeMessageMap.transport_event_id, BridgeMessageMap.card_answer)
            .where(
                BridgeMessageMap.tenant_id == cards[0].tenant_id,
                BridgeMessageMap.transport_event_id.in_(by_event),
                BridgeMessageMap.card_answer.is_not(None),
            )
            .order_by(BridgeMessageMap.created_at)
        ):
            card_id = by_event[event_id]
            if card_id not in answers and isinstance(answer, dict):
                answers[card_id] = ChatCardAnswer(
                    by=str(answer.get("by", "")), label=str(answer.get("label", ""))
                )
    return answers


def _card_press(message: Message) -> ChatCardPress | None:
    press = (message.content or {}).get(UI_PRESS_KEY)
    if not isinstance(press, dict):
        return None
    card_id, action, label = (
        press.get("card_event_id"),
        press.get("action"),
        press.get("label"),
    )
    if (
        not isinstance(card_id, str)
        or not isinstance(action, str)
        or not isinstance(label, str)
    ):
        return None
    return ChatCardPress(card_id=card_id, action=action, label=label)


def _agent_change(message: Message) -> ChatAgentChange | None:
    content = message.content or {}
    change = content.get(AGENT_CHANGE_KEY)
    if ADMIN_MARKER not in content or not isinstance(change, dict):
        return None
    agent_name, nonce = change.get("agent"), change.get("nonce")
    text, owner, expires_at = (
        change.get("text"),
        change.get("owner"),
        change.get("expires_at"),
    )
    if (
        not isinstance(agent_name, str)
        or not isinstance(nonce, str)
        or not isinstance(text, str)
        or not isinstance(owner, str)
        or not isinstance(expires_at, int)
    ):
        return None
    owner_id = change.get("owner_id")
    return ChatAgentChange(
        agent_name=agent_name,
        nonce=nonce,
        text=_approver_named(text, message),
        owner_name=owner,
        expires_at=expires_at,
        owner_id=owner_id if isinstance(owner_id, str) else None,
    )


def _approver_named(text: str, message: Message) -> str:
    """`text` with the approver a request tags by their account on the room's
    platform (`APPROVER_MENTION_KEY`) named as they are in Switch: the chat
    shows the person, not a handle on another platform."""
    mention = (message.content or {}).get(APPROVER_MENTION_KEY)
    if not isinstance(mention, dict):
        return text
    handle, name = mention.get("handle"), mention.get("name")
    if not isinstance(handle, str) or not handle or not isinstance(name, str):
        return text
    return mention_regex(handle).sub(lambda _match: name, text)


def _byline(text: str, message: Message) -> str:
    """What heads a platform message sent for someone (a room schedule's post,
    say), so the chat shows whom it speaks for as the bridges do: "On behalf
    of" the agent or person, by their Switch name. Nothing for a message for
    no one, a thread reply (its root said it), or a text that names them
    already (a template kickoff's headline)."""
    person = platform_on_behalf_of(message.content or {})
    if (
        person is None
        or message.thread_root_event_id is not None
        or named_as_a_word(person.label, text) is not None
    ):
        return ""
    return f"On behalf of {person.label}:\n\n"


def _utf16_length(text: str) -> int:
    """How long `text` is as JavaScript counts, the unit `ChatMention` uses."""
    return len(text.encode("utf-16-le")) // 2


def _agent_change_settled(message: Message) -> ChatAgentChangeSettled | None:
    content = message.content or {}
    settled = content.get(AGENT_CHANGE_SETTLED_KEY)
    if ADMIN_MARKER not in content or not isinstance(settled, dict):
        return None
    notice_id, text = settled.get("notice_event_id"), settled.get("text")
    state, expires_at = settled.get("state"), settled.get("expires_at")
    if (
        not isinstance(notice_id, str)
        or not isinstance(text, str)
        or not isinstance(state, str)
        or not (expires_at is None or isinstance(expires_at, int))
    ):
        return None
    return ChatAgentChangeSettled(
        notice_id=notice_id, state=state, text=text, expires_at=expires_at
    )


def _secret_request(message: Message) -> ChatSecretRequest | None:
    content = message.content or {}
    if ADMIN_MARKER not in content:
        return None
    state = content.get(SECRET_REQUEST_STATE_KEY)
    if isinstance(state, dict):
        request_id, agent_id = state.get("request_id"), state.get("agent_id")
        said, expires_at = state.get("state"), state.get("expires_at")
        if (
            isinstance(request_id, str)
            and isinstance(agent_id, str)
            and said in ("asked", "granted", "declined")
            and (expires_at is None or isinstance(expires_at, str))
        ):
            return ChatSecretRequest(
                request_id=request_id,
                agent_id=agent_id,
                state=said,
                expires_at=expires_at,
            )
    asking = content.get(SECRET_REQUEST_KEY)
    if not isinstance(asking, str) or not asking:
        return None
    return ChatSecretRequest(
        request_id=asking, agent_id=None, state="asked", expires_at=None
    )


def _kickoff(message: Message) -> ChatKickoff | None:
    """The kickoff a platform message carries, or None. Only the request
    itself counts: it is the one platform message on someone's behalf that
    asks for answers in the channel. Its one-line headline is left a notice."""
    content = message.content or {}
    person = platform_on_behalf_of(content)
    if person is None or not platform_replies_in_channel(content):
        return None
    body = message.body or ""
    _, found, note = body.partition(TRACE_OPENING)
    return ChatKickoff(
        name=person.name,
        agent_id=person.agent_id,
        user_id=person.user_id,
        agent_note=f"{TRACE_OPENING}{note}".strip() if found else None,
    )


def _named_user_ids(message: Message) -> list[str]:
    mentions = message.content.get(MENTIONS_KEY)
    if not isinstance(mentions, dict):
        return []
    return [each for each in mentions.get("user_ids") or [] if isinstance(each, str)]


def _mentions(message: Message) -> list[ChatMention]:
    mentions = message.content.get(MENTIONS_KEY)
    if not isinstance(mentions, dict):
        return []
    return [ChatMention.model_validate(span) for span in mentions.get("spans") or []]

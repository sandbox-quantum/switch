"""What an agent is handed with a message it is asked, in a room whose people
treat its threads as one conversation (`messaging_platforms.threads_share_context`,
Zulip): the room's messages since the agent was last asked there.

A person on Zulip asks in one topic about something settled in another, where
nobody tagged the agent. The agent is not woken for those messages, so it is
handed them with the next one it is asked: every thread, oldest first, each as
`read_context` shows it, plus the thread it is in.

The window runs from the agent's last asked message in the room, or from what
it last read of the room, whichever is later, up to the message it is asked
now. It is worked out from the room's log each time the message is handed
over, never stored, so a message handed over again after a dropped stream
carries the same context, and consecutive questions share none: each window
ends where the next begins. It leaves out the agent's own messages, and
starts no earlier than the retention window of the agent's own events
(`EventBuffer`), the furthest back its last asked message can be known.

Only the newest `CONTEXT_MESSAGES` messages are handed over, each cut at
`CONTEXT_BODY_CHARS`; `earlier` counts the rest of the window, which the agent
reads with `read_context` if it needs them.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.attachments import ATTACHMENT_GROUP_KEY
from switch_core.bridges.agent.protocol.timeline import (
    coalesce_attachment_groups,
    thread_of,
    timeline_entry,
)
from switch_core.db.models import CollaborationBridge, Message, Room
from switch_core.db.stores.message_store import MessageStore
from switch_core.messaging_platforms import threads_share_context

#: How many of the window's messages are handed over: its newest.
CONTEXT_MESSAGES = 20
#: Where a message's text is cut. A long message is still named, and
#: `read_context` gives the whole of it.
CONTEXT_BODY_CHARS = 2000
# Rows read, newest first, to find the newest `CONTEXT_MESSAGES` messages: a
# post of several files is a row per file, at most ten (`MAX_FILES_PER_SEND`).
_ROWS_READ = CONTEXT_MESSAGES * 10

#: Why messages from before the window may be missing too, when nothing
#: recorded what the agent had seen of the room or when it was last asked.
NOTHING_RECORDED = (
    "nothing recorded what you had already seen of this room, so older messages "
    "may be missing too"
)
#: Why messages from before the window may be missing too, when the agent was
#: last asked or last read the room longer ago than the window reaches.
PAST_THE_WINDOW = (
    "you were last asked here, or last read this room, longer ago than this "
    "reaches, so older messages may be missing too"
)

# Where the window starts: what the agent last read of the room
# (`agent_room_reads.caught_up_seq`), the agent's newest own event for a
# message it was asked before this one, and the room's retention window (its
# newest row sent before `:cutoff`). The agent's user id comes with them, to
# leave its own messages out, and the key of the message asked now, whose
# earlier files (a post of several is a row per file) are not context.
_BOUNDS = text(
    """
    SELECT
      (SELECT r.caught_up_seq FROM agent_room_reads r
        WHERE r.agent_id = :agent_id AND r.room_id = :room_id) AS caught_up,
      (SELECT max(e.room_seq) FROM agent_events e
        WHERE e.agent_id = :agent_id
          AND e.room_id = :room_id
          AND e.room_seq < :through
          AND e.type = 'message'
          AND e.payload -> 'payload' ->> 'addressed' = 'true') AS asked,
      coalesce((SELECT m.seq FROM messages m
        WHERE m.room_id = :room_id AND m.sent_at < :cutoff
        ORDER BY m.sent_at DESC, m.seq DESC
        LIMIT 1), 0) AS window_start,
      coalesce((SELECT c.matrix_user_id FROM clients c
        JOIN agents a ON a.client_id = c.id
        WHERE a.id = :agent_id), '') AS me,
      (SELECT coalesce(m.content -> 'com.switch.attachment_group' ->> 'id',
                       m.transport_event_id)
        FROM messages m
        WHERE m.room_id = :room_id AND m.seq = :through) AS asked_key
    """
)

# A message's key: its attachment group's id for a post of several files, its
# own event id otherwise (`event_buffer.message_key`).
_MESSAGE_KEY = func.coalesce(
    Message.content[ATTACHMENT_GROUP_KEY]["id"].astext, Message.transport_event_id
)


@dataclass(frozen=True)
class RoomContext:
    """The room's messages handed over with one asked message.

    `messages` are the newest of the window, oldest first, each a
    `read_context` entry with `thread_id` (its thread's root, None at the
    top level) and, where its text was cut, `cut`. `earlier` counts the
    window's older messages left out. `reason` says why messages from before
    the window may be missing as well, and is None when the window starts
    where the agent was last asked or last read the room.
    """

    messages: list[dict[str, Any]]
    earlier: int
    reason: str | None

    def as_json(self) -> dict[str, Any]:
        return {
            "messages": self.messages,
            "earlier": self.earlier,
            "reason": self.reason,
        }


async def sharing_rooms(session: AsyncSession, room_ids: Collection[str]) -> set[str]:
    """Which of these rooms are on a platform whose people treat a channel's
    threads as one conversation."""
    if not room_ids:
        return set()
    rows = await session.execute(
        select(Room.id, CollaborationBridge.type)
        .join(
            CollaborationBridge,
            (CollaborationBridge.tenant_id == Room.tenant_id)
            & (CollaborationBridge.id == Room.bridge_id),
        )
        .where(Room.id.in_(list(room_ids)))
    )
    return {room_id for room_id, kind in rows if threads_share_context(kind)}


async def read_room_context(
    session: AsyncSession,
    *,
    agent_id: str,
    positions: Iterable[tuple[str, int]],
    retention_seconds: float,
) -> dict[tuple[str, int], RoomContext]:
    """The context handed over with each asked message at (room, `messages.seq`)
    in `positions`, for the rooms among them whose people treat threads as one
    conversation. Positions in other rooms are left out of the result."""
    wanted = list(dict.fromkeys(positions))
    rooms = await sharing_rooms(session, {room_id for room_id, _ in wanted})
    cutoff = datetime.now(UTC) - timedelta(seconds=retention_seconds)
    found: dict[tuple[str, int], RoomContext] = {}
    for room_id, through in wanted:
        if room_id in rooms:
            found[(room_id, through)] = await _context_at(
                session,
                agent_id=agent_id,
                room_id=room_id,
                through=through,
                cutoff=cutoff,
            )
    return found


async def _context_at(
    session: AsyncSession,
    *,
    agent_id: str,
    room_id: str,
    through: int,
    cutoff: datetime,
) -> RoomContext:
    bounds = (
        await session.execute(
            _BOUNDS,
            {
                "agent_id": agent_id,
                "room_id": room_id,
                "through": through,
                "cutoff": cutoff,
            },
        )
    ).one()
    known = max(
        (seq for seq in (bounds.caught_up, bounds.asked) if seq is not None),
        default=None,
    )
    if known is None:
        reason: str | None = NOTHING_RECORDED
        after = bounds.window_start
    elif known < bounds.window_start:
        reason = PAST_THE_WINDOW
        after = bounds.window_start
    else:
        reason = None
        after = known
    in_window = (
        Message.room_id == room_id,
        Message.seq > after,
        Message.seq < through,
        Message.seq > 0,
        Message.event_type == "m.room.message",
        Message.sender_id != bounds.me,
        _MESSAGE_KEY.is_distinct_from(bounds.asked_key),
    )
    total = await session.scalar(
        select(func.count(func.distinct(_MESSAGE_KEY))).where(*in_window)
    )
    rows = list(
        (
            await session.scalars(
                select(Message)
                .where(*in_window)
                .order_by(Message.seq.desc())
                .limit(_ROWS_READ)
            )
        ).all()
    )
    attachments = await MessageStore().attachments_for(
        session, [row.id for row in rows]
    )
    rows, attachments = coalesce_attachment_groups(rows, attachments)
    newest = rows[:CONTEXT_MESSAGES]
    messages = [_entry(row, attachments.get(row.id, [])) for row in reversed(newest)]
    return RoomContext(
        messages=messages,
        earlier=max(int(total or 0) - len(messages), 0),
        reason=reason,
    )


def _entry(row: Message, attachments: list[Any]) -> dict[str, Any]:
    entry = timeline_entry(row, attachments)
    root = thread_of(row)
    entry["thread_id"] = None if root == row.transport_event_id else root
    body = entry["body"] or ""
    if len(body) > CONTEXT_BODY_CHARS:
        entry["body"] = body[:CONTEXT_BODY_CHARS]
        entry["cut"] = True
    return entry

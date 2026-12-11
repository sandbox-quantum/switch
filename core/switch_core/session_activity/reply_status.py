"""A turn's status drawn on the agent's own posts (`progress_follows_reply`).

Experimental, and Slack only. With it on, a turn gets no status message of its
own: the asking message carries the working marker until the turn ends, as it
does without, and the status (the turn's steps, the stop control, how long it
took) is drawn under the agent's latest post in the conversation.

The conversation is where the person asked: anywhere in the channel, a new
thread included, for a message at the channel root, and that thread for a
message in a thread.

The status moves down to a newer post only once the agent has kept working a
few seconds after it, so a burst of posts does not drag it along, and an
answer the agent ends its turn on takes it at once. The first post to carry
it takes it at once too.

An agent that has said nothing a few seconds after it was asked, or after a
message was steered into its turn, gets a post in its name that carries the
status until the agent posts. A question or approval it is waiting on counts
as having said something.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import AgentSessionActivityItem, BridgeMessageMap, Message

#: The line an agent's session host posts in the agent's name as a session
#: starts (`SESSION_STARTING_MESSAGE` in Console's host). Not posted with this
#: on: the asking message's marker already says the agent is on it.
HOST_SESSION_STARTING_LINE = "Starting a session to handle this — one moment."

#: Posted in the agent's name when it has said nothing since it was asked.
STARTING_TO_WORK = "Starting to work…"

#: Posted in the agent's name when it has said nothing since a message was
#: steered into its turn.
PICKING_UP_STEER = "Got it, taking that into account…"

#: How long the agent has to say something before a post is made for it.
GRACE = timedelta(seconds=15)

#: How long the agent has to keep working after a post before the status moves
#: down to it.
MOVE_AFTER = timedelta(seconds=3)

#: How long after a turn's end was recorded a post still counts as its own:
#: the post can reach the platform a moment after the host reports the end.
ENDED_SLACK = timedelta(seconds=5)


@dataclass(frozen=True)
class Reply:
    """An agent's post the turn's status can be drawn on."""

    ref: str
    sent_at: datetime


async def latest_reply(
    db: AsyncSession,
    *,
    bridge_id: str,
    channel_id: str,
    agent_client_id: str,
    turn_row: AgentSessionActivityItem,
    ended: bool,
) -> Reply | None:
    """The agent's latest post on this bridge in the turn's conversation while
    the turn ran, or None when it has posted nothing there.

    Only posts the platform has: one the bridge has not relayed yet is not a
    place anything can be drawn on.
    """
    query = (
        select(Message.sent_at, BridgeMessageMap.external_post_id)
        .join(
            BridgeMessageMap,
            (BridgeMessageMap.transport_event_id == Message.transport_event_id)
            & (BridgeMessageMap.bridge_id == bridge_id)
            & (BridgeMessageMap.external_channel_id == channel_id),
        )
        .where(
            Message.room_id == turn_row.room_id,
            Message.sender_client_id == agent_client_id,
            Message.sent_at >= turn_row.created_at,
            BridgeMessageMap.external_post_id.is_not(None),
        )
        .order_by(Message.seq.desc())
        .limit(1)
    )
    if ended:
        # Not a later turn's post: an ended turn's status stays on its own.
        query = query.where(Message.sent_at <= turn_row.updated_at + ENDED_SLACK)
    if not asked_at_root(turn_row):
        query = query.where(Message.thread_root_event_id == turn_row.thread_id)
    found = (await db.execute(query)).first()
    if found is None:
        return None
    sent_at, ref = found
    return Reply(ref=ref, sent_at=sent_at)


def asked_at_root(turn_row: AgentSessionActivityItem) -> bool:
    """Whether the turn's message was posted at the channel root. A host
    records a root message's turn with the message as its own thread."""
    return turn_row.thread_id in (None, turn_row.message_id)

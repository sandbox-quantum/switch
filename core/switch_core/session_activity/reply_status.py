"""A turn's status drawn on the agent's own posts.

Where the platform can draw it there (`draws_status_on_posts`: Slack), a turn
keeps no status message of its own: the asking message carries the working
marker until the turn ends, and the status (the turn's steps, the stop
control) is drawn under the agent's latest post in the conversation while the
turn runs. A turn that ends well leaves no status; one that failed or was
stopped keeps its status, which says so.

The conversation is where the person asked: anywhere in the channel, a new
thread included, for a message at the channel root, and that thread for a
message in a thread.

The status moves down to each newer post as soon as it is posted. The post it
leaves keeps it as it stood, under a header saying it went on below, never
redrawn, and with OK in place of the stop control, so nothing above the
new post changes height as it arrives. Those left behind come down together
`LEFT_FOR` after the agent's latest post, or at once when someone presses
OK (`DISMISS_ACTION`) on any of them.

A turn has a status from its start: until the agent posts, the status is a
post of its own in the agent's name, with no words. The agent's first post
takes the status as any newer post does, and the post that carried it is left
behind like any other, then deleted. A turn waiting on a question or approval before the
agent has posted gets none: the card is there to see. Nothing is posted for
the agent when a message is steered into its turn.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import AgentSessionActivityItem, BridgeMessageMap, Message

#: The line an agent's session host posts in the agent's name as a session
#: starts (`SESSION_STARTING_MESSAGE` in Console's host). Not posted, on any
#: platform: the asking message's marker already says the agent is on it.
HOST_SESSION_STARTING_LINE = "Starting a session to handle this — one moment."

#: How long after the agent's latest post the statuses left behind on its
#: earlier posts come down.
LEFT_FOR = timedelta(seconds=10)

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

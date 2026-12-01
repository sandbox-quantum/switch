"""A hook for "an agent just posted": the agent bridge calls it after each
message an agent sends, and hosted agents uses it to time a box start's first
reply (`gateway.cloud_controllers.note_first_reply`). Kept apart so the agent
bridge needs nothing of hosted agents.

What it reports is timing only. A failure is logged and never reaches the
agent: the message has been posted either way.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

logger = logging.getLogger(__name__)

ReplyObserver = Callable[[str, datetime], Awaitable[None]]

_observer: ReplyObserver | None = None


def set_reply_observer(observer: ReplyObserver | None) -> None:
    global _observer
    _observer = observer


async def agent_replied(agent_id: str, at: datetime) -> None:
    observer = _observer
    if observer is None:
        return
    try:
        await observer(agent_id, at)
    except Exception as exc:
        logger.warning(
            "Could not time agent %s's reply for its box start (%s).",
            agent_id,
            type(exc).__name__,
        )

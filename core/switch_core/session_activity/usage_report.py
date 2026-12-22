"""What an agent has used in a room, as `!usage` answers it.

Read from the turn rows its host reported there: how full the provider's
context was as the latest turn ended, the last compaction, and how the
latest turn went. A reset keeps the session's id, so nothing here is totalled
per session; each figure is the newest of its kind. Nothing is kept for it
beyond those rows, so what their retention has pruned is not seen.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.bridges.collaboration.session.renderers import (
    format_duration,
    turn_state,
)
from switch_core.db.models import AgentSessionActivityItem
from switch_core.db.stores.session_activity_store import AgentSessionActivityStore
from switch_core.session_activity.bridge_turns import turn_view
from switch_core.sessions.contract import TURN_ENDED

NO_TURNS = "I haven't worked in this room yet, so there is nothing to report."

# How many of the agent's latest turns in the room are read for the figures.
RECENT_TURNS = 200

_COMPACTED_BY = {
    "auto": "by my provider",
    "manual": "on request",
    "early": "early, past my compaction threshold",
}


async def usage_report(
    session: AsyncSession, agent_id: str, room_id: str, now: datetime
) -> str:
    """The agent's own account of its recent work in `room_id`."""
    store = AgentSessionActivityStore()
    turns = await store.newest_turns_in_room(session, agent_id, room_id, RECENT_TURNS)
    if not turns:
        return NO_TURNS
    last = turns[0]
    last_rows = await store.turn(session, agent_id, last.session_id, last.turn_id)
    return describe_usage(turns, last_rows, now)


def describe_usage(
    turns: list[AgentSessionActivityItem],
    last_rows: list[AgentSessionActivityItem],
    now: datetime,
) -> str:
    """`turns` are the agent's turn rows in the room, newest first; `last_rows`
    every row of the newest."""
    return "\n".join(
        [
            _context_line(turns, now),
            _compaction_line(turns, now),
            _last_turn_line(last_rows, now),
        ]
    )


def _context_line(turns: list[AgentSessionActivityItem], now: datetime) -> str:
    measured = next(
        (
            turn
            for turn in turns
            if turn.status in TURN_ENDED and turn.context_used_tokens is not None
        ),
        None,
    )
    if measured is None or measured.context_used_tokens is None:
        return "**Context:** my provider hasn't said how full it is."
    used = token_count(measured.context_used_tokens)
    window = measured.context_window_tokens
    when = f"as my turn {_ago(measured.updated_at, now)} left it"
    if not window:
        return f"**Context:** {used} tokens, {when}."
    percent = round(100 * measured.context_used_tokens / window)
    return (
        f"**Context:** {used} of {token_count(window)} tokens ({percent}% full), "
        f"{when}."
    )


def _compaction_line(turns: list[AgentSessionActivityItem], now: datetime) -> str:
    compacted = next((turn for turn in turns if turn.compactions), None)
    if compacted is None or not compacted.compactions:
        return "**Compacted:** not recently."
    latest = compacted.compactions[-1]
    line = (
        f"**Compacted:** last {_ago(compacted.updated_at, now)}, "
        f"{_COMPACTED_BY.get(latest['trigger'], latest['trigger'])}"
    )
    before, after = latest.get("tokens_before"), latest.get("tokens_after")
    if before is not None and after is not None:
        line += f" ({token_count(before)} → {token_count(after)})"
    return line + "."


def _last_turn_line(last_rows: list[AgentSessionActivityItem], now: datetime) -> str:
    view = turn_view(last_rows)
    if view is None:
        return "**Last turn:** not reported yet."
    if view.turn.status == "queued":
        return "**Last turn:** queued, waiting to start."
    if not view.ended:
        elapsed = view.elapsed_seconds(now) or 0
        return f"**Last turn:** working now, for {format_duration(elapsed)} so far."
    state = turn_state(
        view.items,
        view.turn,
        tool_detail=True,
        elapsed_seconds=view.elapsed_seconds(now),
    )
    return f"**Last turn:** {_ago(view.row.updated_at, now)}. {state}"


def token_count(tokens: int) -> str:
    """A token count as a reader skims it: 950, 12k, 1.2M."""
    if tokens < 1000:
        return str(tokens)
    if tokens < 999_500:
        return f"{round(tokens / 1000)}k"
    return f"{tokens / 1_000_000:.1f}".removesuffix(".0") + "M"


def _ago(when: datetime, now: datetime) -> str:
    seconds = max((now - when).total_seconds(), 0)
    if seconds < 60:
        return "just now"
    for unit, size in (("day", 86_400), ("hour", 3_600), ("minute", 60)):
        if seconds >= size:
            count = int(seconds // size)
            noun = unit if count == 1 else f"{unit}s"
            return f"{count} {noun} ago"
    raise AssertionError("unreachable")

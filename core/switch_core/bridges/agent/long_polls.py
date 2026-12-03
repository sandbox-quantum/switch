"""How many long polls an agent holds at once, and how long one waits.

A long poll (`/events`, `/notifications`, a room's `/events`) holds no
database connection while it waits, so it runs outside admission
(`admission.py`), but every one held is woken by each event for its agent and
reads the database then. An agent holds at most `per_agent` at once in a
process; past that a new one is answered 429 with `Retry-After`. The wait a
client asks for is held to `max_timeout_s`: the poll answers sooner, with
nothing when nothing came, and the client polls again. Today's clients use the
agent's WebSocket instead; these routes remain for older ones.
"""

from __future__ import annotations

import math
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, HTTPException, Query

from switch_core.bridges.agent.admission import RETRY_AFTER_S
from switch_core.bridges.agent.auth import get_agent_from_scope
from switch_core.bridges.agent.dependencies import get_config
from switch_core.config import SwitchConfig
from switch_core.db.models import Agent
from switch_core.observability.catalogue import AGENT_REQUESTS_TURNED_AWAY
from switch_core.observability.metrics import metrics
from switch_core.open_gate import BUSY

_PROCESS: dict[str, LongPolls] = {}


class LongPolls:
    def __init__(self, *, per_agent: int, max_timeout_s: float) -> None:
        self.per_agent = per_agent
        self.max_timeout_s = max_timeout_s
        self._held: dict[str, int] = {}

    def timeout(self, asked: float) -> float:
        """The wait a poll asked for, held to the ceiling."""
        if not math.isfinite(asked) or asked < 0:
            return 0.0
        return min(asked, self.max_timeout_s)

    def take(self, agent_id: str) -> None:
        """Hold one of the agent's polls, or raise `HTTPException` (429) when
        it holds as many as it may."""
        held = self._held.get(agent_id, 0)
        if held >= self.per_agent:
            metrics().increment(AGENT_REQUESTS_TURNED_AWAY, {"reason": "long_poll"})
            raise HTTPException(
                status_code=429,
                detail={
                    "code": BUSY,
                    "message": f"This agent already has {self.per_agent} long "
                    "polls waiting, the most Switch holds for one. Wait for one "
                    "to answer before opening another.",
                    "retry_after_s": RETRY_AFTER_S,
                },
                headers={"Retry-After": str(RETRY_AFTER_S)},
            )
        self._held[agent_id] = held + 1

    def give_back(self, agent_id: str) -> None:
        left = self._held.get(agent_id, 0) - 1
        if left > 0:
            self._held[agent_id] = left
        else:
            self._held.pop(agent_id, None)


def get_long_polls(config: Annotated[SwitchConfig, Depends(get_config)]) -> LongPolls:
    """The process's one `LongPolls`, made from the configuration the first
    time a long poll asks for it."""
    polls = _PROCESS.get("long_polls")
    if polls is None:
        polls = _PROCESS["long_polls"] = LongPolls(
            per_agent=config.agent_long_polls_per_agent,
            max_timeout_s=config.agent_long_poll_max_timeout_s,
        )
    return polls


async def held_long_poll(
    agent: Annotated[Agent, Depends(get_agent_from_scope)],
    long_polls: Annotated[LongPolls, Depends(get_long_polls)],
    timeout: Annotated[float, Query()] = 10,
) -> AsyncIterator[float]:
    """The wait a long poll runs for, held to its ceiling, while the poll
    holds one of its agent's long polls (`LongPolls.take`)."""
    long_polls.take(agent.id)
    try:
        yield long_polls.timeout(timeout)
    finally:
        long_polls.give_back(agent.id)

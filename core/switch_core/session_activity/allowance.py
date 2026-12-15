"""How many activity rows one agent's session hosts may add.

A session host reports each step of a turn as a row keyed by ids it makes up
(`session_activity_items`), kept for `ACTIVITY_RETENTION`. A report that
updates a row Switch already holds costs nothing new and is never charged
here, so a host replaying its journal after a restart is never refused. A
report that would add a row is admitted only within the agent's allowance:
`session_activity_new_rows_burst` at once, then
`session_activity_new_rows_per_second`, and only while the agent holds fewer
than `session_activity_max_rows_per_agent` rows and the session fewer than
`session_activity_max_rows_per_session`. Past the rate it is refused with 429,
which a host sends again; past a cap the route leaves the step out and
answers that it was not recorded (`report_activity`). Never stored in part.

The session id is not checked against a session Switch knows: the host mints
it and Switch keeps no record of a host's sessions before their first report,
so the caps bound what made-up ids can cost instead.

The rate is counted in each process, like the send rate
(`delivery/send_limits.py`). The row counts are read from the database and
kept for `RECOUNT_AFTER`, or for `RECOUNT_NEAR_CAP` once near a cap, with this
process's own additions on top, so every process refuses at the cap give or
take what the processes added within that second.
"""

from __future__ import annotations

import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.session_activity_store import AgentSessionActivityStore
from switch_core.sessions.errors import SessionError

if TYPE_CHECKING:
    from switch_core.config import SwitchConfig

#: How long a row count read from the database is trusted, with this
#: process's own additions on top.
RECOUNT_AFTER = 60.0
#: Past this share of a cap, a count is trusted for `RECOUNT_NEAR_CAP` only,
#: so a read that costs up to the cap in index entries runs at most once a
#: second per agent or session near it.
NEAR_CAP = 0.9
RECOUNT_NEAR_CAP = 1.0
#: Agents and sessions tracked at once; past it, the oldest are forgotten.
MAX_TRACKED = 10_000


@dataclass
class _Bucket:
    tokens: float
    at: float


@dataclass
class _Count:
    rows: int
    read_at: float


class ActivityAllowance:
    def __init__(
        self,
        *,
        burst: int,
        per_second: float,
        max_rows_per_agent: int,
        max_rows_per_session: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._burst = burst
        self._per_second = per_second
        self._max_per_agent = max_rows_per_agent
        self._max_per_session = max_rows_per_session
        self._clock = clock
        self._store = AgentSessionActivityStore()
        self._buckets: dict[tuple[str, str], _Bucket] = {}
        self._counts: dict[tuple[str, ...], _Count] = {}

    @classmethod
    def from_config(cls, config: SwitchConfig) -> ActivityAllowance:
        return cls(
            burst=config.session_activity_new_rows_burst,
            per_second=config.session_activity_new_rows_per_second,
            max_rows_per_agent=config.session_activity_max_rows_per_agent,
            max_rows_per_session=config.session_activity_max_rows_per_session,
        )

    async def admit(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        tenant_id: str,
        agent_id: str,
        session_id: str,
        turn_id: str,
        item_id: str,
    ) -> None:
        """Raise `SessionError` (429) if a report that adds a row may not."""
        async with tenant_session(session_factory, tenant_id) as db:
            if await self._store.exists(db, agent_id, session_id, turn_id, item_id):
                return
            self._take(tenant_id, agent_id)
            await self._require_under(
                (tenant_id, agent_id),
                self._max_per_agent,
                lambda limit: self._store.count_rows(db, agent_id, None, limit),
                f"This agent already holds {self._max_per_agent} session activity "
                "rows, the most Switch keeps for one agent. Rows are deleted as "
                "they reach their retention: report new steps again later, or ask "
                "the operator to raise SESSION_ACTIVITY_MAX_ROWS_PER_AGENT.",
            )
            await self._require_under(
                (tenant_id, agent_id, session_id),
                self._max_per_session,
                lambda limit: self._store.count_rows(db, agent_id, session_id, limit),
                f"Session {session_id} already holds {self._max_per_session} activity "
                "rows, the most Switch keeps for one session. Rows are deleted as "
                "they reach their retention: report new steps again later, start a "
                "new session for the room, or ask the operator to raise "
                "SESSION_ACTIVITY_MAX_ROWS_PER_SESSION.",
            )
        for key in ((tenant_id, agent_id), (tenant_id, agent_id, session_id)):
            held = self._counts.get(key)
            if held is not None:
                held.rows += 1

    def _take(self, tenant_id: str, agent_id: str) -> None:
        now = self._clock()
        key = (tenant_id, agent_id)
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= MAX_TRACKED:
                self._forget(self._buckets)
            bucket = self._buckets[key] = _Bucket(tokens=float(self._burst), at=now)
        bucket.tokens = min(
            float(self._burst), bucket.tokens + (now - bucket.at) * self._per_second
        )
        bucket.at = now
        if bucket.tokens < 1:
            wait = math.ceil((1 - bucket.tokens) / self._per_second)
            raise SessionError(
                "RATE_LIMITED",
                f"This agent is adding session activity rows faster than "
                f"{self._per_second:g} a second. Report this step again in "
                f"{wait} s.",
            )
        bucket.tokens -= 1

    async def _require_under(
        self,
        key: tuple[str, ...],
        cap: int,
        count: Callable[[int], Awaitable[int]],
        refusal: str,
    ) -> None:
        now = self._clock()
        held = self._counts.get(key)
        trusted_for = (
            RECOUNT_NEAR_CAP
            if held is not None and held.rows >= cap * NEAR_CAP
            else RECOUNT_AFTER
        )
        if held is None or now - held.read_at >= trusted_for:
            rows = await count(cap)
            if held is None and len(self._counts) >= MAX_TRACKED:
                self._forget(self._counts)
            held = self._counts[key] = _Count(rows=rows, read_at=now)
        if held.rows >= cap:
            raise SessionError("LIMIT_REACHED", refusal)

    @staticmethod
    def _forget(tracked: dict[Any, Any]) -> None:
        for key in list(tracked)[: len(tracked) // 10 or 1]:
            del tracked[key]

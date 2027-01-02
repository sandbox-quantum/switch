"""Holding a transaction open until another one is waiting on it.

A test of two racing transactions needs the second to reach the first's lock
before the first commits. Sleeping for long enough is a guess that a slow
machine gets wrong, and gets wrong quietly: the test still passes, having raced
nothing. Postgres knows who is waiting on whom, so ask it.
"""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Far longer than a statement takes to reach a lock; only a stuck test gets here.
_GIVE_UP_AFTER_SECONDS = 30.0


async def until_blocked_by(session: AsyncSession, other: asyncio.Task[Any]) -> bool:
    """Return once a statement on another connection waits for a lock that
    `session`'s open transaction holds, or once `other`, the task making that
    statement, has ended. True when something waited.

    Asked over `session` itself, which takes no lock and ends no transaction,
    and asked of `pg_locks`: `pg_stat_activity` is a snapshot kept until the
    transaction ends, so the one that is open here would never see a newcomer.
    Each turn is a round trip to the database, so the loop yields without
    sleeping, and it ends when `other` does. A task stuck on something other
    than this lock would keep it turning, so it gives up after
    `_GIVE_UP_AFTER_SECONDS` and says so; the limit is looked at between round
    trips, never by cancelling one.
    """
    loop = asyncio.get_running_loop()
    give_up_at = loop.time() + _GIVE_UP_AFTER_SECONDS
    while not other.done():
        waiting = await session.scalar(
            text(
                "SELECT count(*) FROM pg_locks WHERE NOT granted "
                "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
            )
        )
        if waiting:
            return True
        if loop.time() > give_up_at:
            raise AssertionError(
                f"after {_GIVE_UP_AFTER_SECONDS:.0f} s the other task had neither "
                "ended nor waited on this transaction's lock: it is stuck on "
                "something else"
            )
    return False

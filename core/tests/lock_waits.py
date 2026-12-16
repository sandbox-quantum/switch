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


async def until_blocked_by(session: AsyncSession, other: asyncio.Task[Any]) -> bool:
    """Return once a statement on another connection waits for a lock that
    `session`'s open transaction holds, or once `other`, the task making that
    statement, has ended. True when something waited.

    Asked over `session` itself, which takes no lock and ends no transaction,
    and asked of `pg_locks`: `pg_stat_activity` is a snapshot kept until the
    transaction ends, so the one that is open here would never see a newcomer.
    Each turn is a round trip to the database, so the loop yields without
    sleeping, and it ends when `other` does.
    """
    while not other.done():
        waiting = await session.scalar(
            text(
                "SELECT count(*) FROM pg_locks WHERE NOT granted "
                "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
            )
        )
        if waiting:
            return True
    return False

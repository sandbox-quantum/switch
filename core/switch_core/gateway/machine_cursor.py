"""The hosted controller machine list's cursor: only what changed since the last read.

`GET /hosted-controller/machines?since=<cursor>` answers with the machines
written since the cursor was handed out, the ones deleted since, and a new
cursor. `since=start` answers with the whole list and a first cursor. Without
`since` the answer is exactly what it always was, with no cursor: a controller
that never sends `since` sees the list it always saw.

The cursor is `c1.<xmin>.<ms>`:

- `xmin` is the oldest transaction still running when the list was read
  (`txid_snapshot_xmin`). Every machine row carries the transaction that last
  wrote it (`change_xid`, stamped by a trigger: `db/cloud_machine_changes_ddl.py`),
  and the next read sends every row with `change_xid >= xmin`. A row can be
  sent twice, never missed.
- `ms` is when the list was read, in milliseconds. One field of an entry
  changes with time alone: a given-up box's `egress` turns false once its
  grace (`LATE_GRACE`) ends. Every such box whose grace ended since then, or
  hasn't ended, is sent again too.

A cursor that can't be read, or one from ahead of this database (a database
restored from a backup), is answered with the whole list, marked as such.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Select, and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.models import CloudMachine

# `since=start`: the whole list, and a cursor to read the changes after it.
START = "start"
CURSOR_RE = re.compile(r"c1\.(\d{1,19})\.(\d{1,16})")
# A read's clock and the time a grace ends are both Core's own; this covers
# a request that took a while between them.
GRACE_SLACK = timedelta(minutes=1)


@dataclass(frozen=True)
class Cursor:
    xmin: int
    at: datetime

    def encode(self) -> str:
        return f"c1.{self.xmin}.{int(self.at.timestamp() * 1000)}"


def parse_cursor(raw: str) -> Cursor | None:
    """The cursor, or None for anything that isn't one."""
    found = CURSOR_RE.fullmatch(raw)
    if found is None:
        return None
    try:
        at = datetime.fromtimestamp(int(found.group(2)) / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return Cursor(int(found.group(1)), at)


async def snapshot_cursor(session: AsyncSession, now: datetime) -> tuple[Cursor, int]:
    """The cursor for a read about to be made, and the next transaction id
    (`xmax`) to tell a cursor from ahead of this database. Taken before the
    rows are read: every transaction below `xmin` had finished before this
    statement, so the later read sees all of it."""
    row = (
        await session.execute(
            text(
                "SELECT txid_snapshot_xmin(s), txid_snapshot_xmax(s) "
                "FROM txid_current_snapshot() AS s"
            )
        )
    ).one()
    return Cursor(int(row[0]), now), int(row[1])


def changed_since(
    query: Select[tuple[CloudMachine]], cursor: Cursor, late_grace: timedelta
) -> Select[tuple[CloudMachine]]:
    """`query` narrowed to the machines to send again for `cursor`: every
    row written since (deleted ones included, to say they're gone), and each
    given-up box whose grace ended since the cursor or hasn't ended."""
    grace_from = cursor.at - late_grace - GRACE_SLACK
    return query.where(
        or_(
            CloudMachine.change_xid >= cursor.xmin,
            and_(
                CloudMachine.backend == "box",
                CloudMachine.state == "error",
                CloudMachine.desired_state == "running",
                CloudMachine.updated_at >= grace_from,
            ),
        )
    )


def base_query(scope: str | None) -> Select[tuple[CloudMachine]]:
    query = select(CloudMachine)
    if scope is not None:
        query = query.where(CloudMachine.backend == scope)
    return query

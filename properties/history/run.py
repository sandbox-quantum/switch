"""Unified history-check runner for `properties/history/check.sh`.

Runs `delivery.py` and `session_activity.py` against the same database,
combining their violations into one JSON report when `--json` is given (as
`console/tooling-e2e/src/core/history.ts` expects).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import asyncpg

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import delivery  # noqa: E402
import session_activity  # noqa: E402


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--tag", help="only rooms and agents whose names start so")
    args = parser.parse_args(argv)
    names = ("DB_HOST", "DB_PORT", "DB_OWNER_USER", "DB_OWNER_PASSWORD", "DB_NAME")
    missing = [name for name in names if name not in os.environ]
    if missing:
        print(f"history: {', '.join(missing)} not set", file=sys.stderr)
        return 2
    connection = await asyncpg.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        user=os.environ["DB_OWNER_USER"],
        password=os.environ["DB_OWNER_PASSWORD"],
        database=os.environ["DB_NAME"],
    )
    try:
        deliv_hist = await delivery.load(connection, args.tag)
        sa_hist = await session_activity.load(connection, args.tag)
    finally:
        await connection.close()
    found = [
        *delivery.violations(deliv_hist),
        *session_activity.violations(sa_hist),
    ]
    counts = {
        "rows": sum(map(len, deliv_hist.room_seqs.values())),
        "rooms": len(deliv_hist.room_seqs),
        "events": len(deliv_hist.events),
        "agents": len(deliv_hist.heads),
        "activity_items": len(sa_hist.items),
        "approvals": len(sa_hist.approvals),
    }
    if args.json:
        print(json.dumps({**counts, "violations": found}))
        return 0
    for line in found:
        print(line)
    print(
        f"history: {counts['rows']} rows in {counts['rooms']} rooms, "
        f"{counts['events']} own events, {counts['activity_items']} activity items, "
        f"{counts['approvals']} approvals, checked "
        f"{len(delivery.CHECKS) + len(session_activity.CHECKS)} properties: "
        f"{len(found)} violations"
    )
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))

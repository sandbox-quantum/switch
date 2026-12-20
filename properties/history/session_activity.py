"""History checks for session activity, steering, and approvals: what a finished
run left in `session_activity_items` and `approval_requests`.

    DB_HOST=localhost DB_OWNER_USER=... DB_OWNER_PASSWORD=... DB_NAME=... \\
        uv run --project core python properties/history/session_activity.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import asyncpg

ORPHANED_TURN_TEXT = (
    "Ended by Switch: the agent's session went away before this turn finished."
)
# `answer_approval` checks `_past(expires_at)` before stamping `answered_at = datetime.now(UTC)`,
# so an answer accepted right at the deadline can be stamped moments after `expires_at`.
EXPIRY_TOLERANCE = timedelta(seconds=1)

CHECKS: list[tuple[str, Callable[[ActivityHistory], list[str]]]] = []


def checks(
    property_id: str,
) -> Callable[
    [Callable[[ActivityHistory], list[str]]], Callable[[ActivityHistory], list[str]]
]:
    """Register a check of the property `property_id`, which the gate reads."""

    def register(
        check: Callable[[ActivityHistory], list[str]],
    ) -> Callable[[ActivityHistory], list[str]]:
        CHECKS.append((property_id, check))
        return check

    return register


@dataclass(frozen=True)
class ActivityItem:
    agent_id: str
    session_id: str
    turn_id: str
    item_id: str
    kind: str
    revision: int
    status: str
    text: str
    message_id: str | None
    delivery: str | None
    occurred_at: datetime
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ApprovalRow:
    agent_id: str
    session_id: str
    request_id: str
    turn_id: str
    kind: str
    state: str
    options: list[dict[str, Any]]
    answer: str | None
    answers: list[dict[str, Any]] | None
    answered_by: str | None
    answered_at: datetime | None
    expires_at: datetime | None


@dataclass
class ActivityHistory:
    items: list[ActivityItem] = field(default_factory=list)
    approvals: list[ApprovalRow] = field(default_factory=list)


async def load(connection: asyncpg.Connection, tag: str | None) -> ActivityHistory:
    """Read `session_activity_items` and `approval_requests` in one snapshot."""
    history = ActivityHistory()
    async with connection.transaction(isolation="repeatable_read", readonly=True):
        history.items = [
            ActivityItem(**dict(row))
            for row in await connection.fetch(
                "SELECT i.agent_id, i.session_id, i.turn_id, i.item_id, i.kind, "
                "i.revision, i.status, i.text, i.message_id, i.delivery, "
                "i.occurred_at, i.created_at, i.updated_at "
                "FROM session_activity_items i "
                "JOIN agents a ON a.id = i.agent_id "
                "WHERE $1::text IS NULL OR starts_with(a.name, $1) "
                "ORDER BY i.agent_id, i.session_id, i.turn_id, i.created_at, i.item_id",
                tag,
            )
        ]
        approval_rows = await connection.fetch(
            "SELECT r.agent_id, r.session_id, r.request_id, r.turn_id, r.kind, "
            "r.state, r.options, r.answer, r.answers, r.answered_by, "
            "r.answered_at, r.expires_at "
            "FROM approval_requests r "
            "JOIN agents a ON a.id = r.agent_id "
            "WHERE $1::text IS NULL OR starts_with(a.name, $1) "
            "ORDER BY r.agent_id, r.session_id, r.request_id",
            tag,
        )
        history.approvals = [
            ApprovalRow(
                agent_id=row["agent_id"],
                session_id=row["session_id"],
                request_id=row["request_id"],
                turn_id=row["turn_id"],
                kind=row["kind"],
                state=row["state"],
                options=(
                    json.loads(row["options"])
                    if isinstance(row["options"], str)
                    else list(row["options"] or [])
                ),
                answer=row["answer"],
                answers=(
                    json.loads(row["answers"])
                    if isinstance(row["answers"], str)
                    else row["answers"]
                ),
                answered_by=row["answered_by"],
                answered_at=row["answered_at"],
                expires_at=row["expires_at"],
            )
            for row in approval_rows
        ]
    return history


@checks("steering.order-preserved")
def steered_order_and_no_duplicates(history: ActivityHistory) -> list[str]:
    """Within a turn, steered messages have no duplicate `message_id` and keep
    non-decreasing `occurred_at` in `created_at` arrival order."""
    found = []
    seen: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    last_occurred: dict[tuple[str, str, str], tuple[str, datetime]] = {}
    for item in history.items:
        if (
            item.kind == "user-message"
            and item.delivery == "steered"
            and item.message_id is not None
        ):
            key = (item.agent_id, item.session_id, item.turn_id)
            if item.message_id in seen[key]:
                found.append(
                    f"turn {item.turn_id} of agent {item.agent_id}: steered "
                    f"message {item.message_id} appears more than once"
                )
            else:
                seen[key].add(item.message_id)
            prev = last_occurred.get(key)
            if prev is not None and item.occurred_at < prev[1]:
                found.append(
                    f"turn {item.turn_id} of agent {item.agent_id}: steered "
                    f"message {item.message_id} ({item.occurred_at}) arrived "
                    f"out of order after {prev[0]} ({prev[1]})"
                )
            last_occurred[key] = (item.message_id, item.occurred_at)
    return found


@checks("session.orphaned-turn-reaped-only-offline")
def orphaned_turn_not_reaped_with_open_approval(
    history: ActivityHistory,
) -> list[str]:
    """A turn reaped as orphaned (`ORPHANED_TURN_TEXT`) must not have an open
    approval request waiting for a person."""
    open_turns = {
        (req.agent_id, req.session_id, req.turn_id)
        for req in history.approvals
        if req.state == "open"
    }
    found = []
    for item in history.items:
        if (
            item.item_id == "turn"
            and item.status == "interrupted"
            and item.text == ORPHANED_TURN_TEXT
            and (item.agent_id, item.session_id, item.turn_id) in open_turns
        ):
            found.append(
                f"turn {item.turn_id} of agent {item.agent_id}: reaped as "
                "orphaned while an approval request is still open"
            )
    return found


@checks("session.approval-single-settlement")
def approval_settlement_consistent(history: ActivityHistory) -> list[str]:
    """Every answered approval has an answerer, valid option, and answer time
    at or before expiry; no open approval carries settlement fields."""
    found = []
    for req in history.approvals:
        if req.state == "open":
            if (
                req.answer is not None
                or req.answers is not None
                or req.answered_by is not None
                or req.answered_at is not None
            ):
                found.append(
                    f"request {req.request_id}: state is open but carries "
                    "settlement fields"
                )
        elif req.state == "answered":
            if req.answered_by is None or req.answered_at is None:
                found.append(
                    f"request {req.request_id}: answered without answered_by "
                    "or answered_at"
                )
            if (
                req.expires_at is not None
                and req.answered_at is not None
                and req.answered_at > req.expires_at + EXPIRY_TOLERANCE
            ):
                found.append(
                    f"request {req.request_id}: answered after expires_at "
                    f"({req.answered_at} > {req.expires_at})"
                )
            if req.kind == "approval":
                valid_ids = {opt.get("id") for opt in req.options}
                if req.answer not in valid_ids:
                    found.append(
                        f"request {req.request_id}: answer {req.answer!r} is "
                        f"not among offered options {sorted(valid_ids)}"
                    )
    return found


def violations(history: ActivityHistory) -> list[str]:
    """Every violation of every check, each as `property: what`."""
    return [
        f"{property_id}: {line}"
        for property_id, check in CHECKS
        for line in check(history)
    ]


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--tag", help="only agents whose names start so")
    args = parser.parse_args(argv)
    names = ("DB_HOST", "DB_PORT", "DB_OWNER_USER", "DB_OWNER_PASSWORD", "DB_NAME")
    missing = [name for name in names if name not in os.environ]
    if missing:
        print(f"session_activity: {', '.join(missing)} not set", file=sys.stderr)
        return 2
    connection = await asyncpg.connect(
        host=os.environ["DB_HOST"],
        port=int(os.environ["DB_PORT"]),
        user=os.environ["DB_OWNER_USER"],
        password=os.environ["DB_OWNER_PASSWORD"],
        database=os.environ["DB_NAME"],
    )
    try:
        history = await load(connection, args.tag)
    finally:
        await connection.close()
    found = violations(history)
    counts = {"items": len(history.items), "approvals": len(history.approvals)}
    if args.json:
        print(json.dumps({**counts, "violations": found}))
        return 0
    for line in found:
        print(line)
    print(
        f"session_activity: {counts['items']} items, {counts['approvals']} "
        f"approvals, checked {len(CHECKS)} properties: {len(found)} violations"
    )
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))

"""Deadlines for a box image update, and the stop an urgent one needs.

The box operator updates a box's image only while it's asleep. A box that
stays awake past its update's deadline is flagged; for a `critical` update,
Core tells its owner `CRITICAL_NOTICE` before the deadline, then stops it at
the deadline as if it fell asleep (`idle`), so the next message wakes it as
usual, and the operator updates it in the meantime.

The target (image and severity, from the operator's configuration) and which
awake boxes still run an older image are the caller's: this decides only what
is due, and makes the stop.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.db.stores.hosted_machine_store import CloudMachineStore

Severity = Literal["critical", "high", "medium", "low"]

#: How long a box may stay awake on an older image, by the update's severity.
#: `low` has no deadline: it waits for the box's next sleep, however long.
DEADLINES: dict[Severity, timedelta | None] = {
    "critical": timedelta(hours=24),
    "high": timedelta(hours=72),
    "medium": timedelta(days=14),
    "low": None,
}

#: For a critical update, how long before its deadline the owner is told: the
#: box is stopped at the deadline itself, never after it.
CRITICAL_NOTICE = timedelta(hours=1)


@dataclass(frozen=True)
class UpdateTarget:
    image: str
    severity: Severity
    published_at: datetime

    def deadline(self) -> datetime | None:
        window = DEADLINES[self.severity]
        return None if window is None else self.published_at + window


Due = Literal["none", "flag", "notify", "stop"]


def due(target: UpdateTarget, now: datetime, notified_at: datetime | None) -> Due:
    """What a box still awake on an older image is due now. `high` and
    `medium`: nothing before the deadline, flagged after (it moves on its
    next sleep). `low`: never anything. `critical`: its owner told from
    `CRITICAL_NOTICE` before the deadline, and the box stopped at the
    deadline, whether or not the notice went out (the caller sends it first
    then)."""
    deadline = target.deadline()
    if deadline is None:
        return "none"
    if target.severity != "critical":
        return "flag" if now >= deadline else "none"
    if now >= deadline:
        return "stop"
    if notified_at is None and now >= deadline - CRITICAL_NOTICE:
        return "notify"
    return "none"


async def stop_for_update(
    session: AsyncSession, machine_id: str, now: datetime
) -> bool:
    """Stop an awake box for a critical update, as if it fell asleep (`idle`):
    the next message wakes it as usual, by then on the new image. Never
    replaces a stop that holds the box (a pause, a suspension, an
    administrator's, a turn-off, a move): `stop` leaves those. True when the
    box was set to stop. The caller commits."""
    store = CloudMachineStore()
    machine = await store.locked(session, machine_id)
    if (
        machine is None
        or machine.backend != "box"
        or machine.state == "deleted"
        or machine.desired_state != "running"
    ):
        return False
    store.stop(machine, "idle", now)
    return machine.desired_state == "stopped"

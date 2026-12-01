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

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import ServerAuditAction, record_server_audit_event
from switch_core.db.models import CloudMachine
from switch_core.db.stores.box_update_store import (
    record_notified,
    record_stopped,
    update_record,
)
from switch_core.db.stores.hosted_machine_store import CloudMachineStore, workspaces_on
from switch_core.tenant_context import no_tenant
from switch_core.visibility.box_facts import BOX_KEY

if TYPE_CHECKING:
    from switch_core.config import HostedBoxUpdate

logger = logging.getLogger(__name__)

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

    @classmethod
    def from_config(cls, update: HostedBoxUpdate | None) -> UpdateTarget | None:
        """The target `HOSTED_BOX_UPDATE` names, or None without one."""
        if update is None:
            return None
        return cls(update.image, update.severity, update.published_at)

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


# ── The sweep ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PendingBox:
    """An awake box still on an older image than the target."""

    machine_id: str
    owner_id: str
    tenant_id: str


class PendingUpdates(Protocol):
    """Where the sweep learns the current target and which awake boxes are
    behind it. None for the target when there's no update."""

    async def read(self) -> tuple[UpdateTarget | None, list[PendingBox]]: ...


def digest_of(image: str) -> str:
    """The `sha256:…` digest of a pinned image (`name@sha256:…`), as the
    scaler reports a box's (`heartbeat["box"]["image"]`)."""
    return image.rsplit("@", 1)[-1]


@dataclass(frozen=True)
class StoredPendingUpdates:
    """The awake boxes behind `target`, from the digest the box scaler last
    reported for each (`heartbeat["box"]["image"]`). A box with no digest
    reported yet isn't counted: what it runs isn't known. Each box's
    workspace for the notice is the one it serves."""

    session_factory: async_sessionmaker[AsyncSession]
    target: UpdateTarget | None

    async def read(self) -> tuple[UpdateTarget | None, list[PendingBox]]:
        if self.target is None:
            return None, []
        wanted = digest_of(self.target.image)
        with no_tenant():
            async with self.session_factory() as session:
                rows = (
                    await session.execute(
                        select(
                            CloudMachine.id,
                            CloudMachine.owner_id,
                            CloudMachine.heartbeat,
                        ).where(
                            CloudMachine.backend == "box",
                            CloudMachine.state != "deleted",
                            CloudMachine.desired_state == "running",
                        )
                    )
                ).all()
                await session.commit()
        behind: list[PendingBox] = []
        for machine_id, owner_id, heartbeat in rows:
            running = ((heartbeat or {}).get(BOX_KEY) or {}).get("image")
            if not isinstance(running, str) or running == wanted:
                continue
            served = await workspaces_on(self.session_factory, machine_id)
            if served:
                behind.append(PendingBox(machine_id, owner_id, served[0].tenant_id))
        return self.target, behind


#: The owner notice (`box_update_notice.notify_box_update`, the session factory
#: and mailer bound): called after the sweep has committed, holding nothing.
NotifyOwner = Callable[..., Awaitable[None]]


@dataclass
class SweepResult:
    flagged: list[str] = field(default_factory=list)
    notified: list[str] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)


async def _record(
    session: AsyncSession,
    action: ServerAuditAction,
    box: PendingBox,
    target: UpdateTarget,
    stop_at: datetime,
) -> None:
    await record_server_audit_event(
        session,
        actor_user_id=None,
        action=action,
        target_type="cloud_machine",
        target_id=box.machine_id,
        details={
            "machine_id": box.machine_id,
            "image": target.image,
            "severity": target.severity,
            "stop_at": stop_at.isoformat(),
        },
    )


async def sweep_box_updates(
    session_factory: async_sessionmaker[AsyncSession],
    pending: PendingUpdates,
    notify: NotifyOwner,
    now: datetime,
) -> SweepResult:
    """One pass over the boxes behind the current update: `high` and
    `medium` past their deadline are only flagged (each moves on its next
    sleep); for `critical`, the owner is told from `CRITICAL_NOTICE` before
    the deadline, recorded first so the notice goes at most once per box and
    image, and the box stopped at the deadline (told first if it wasn't).
    A notice that fails is logged, never retried, and never holds the stop.
    Each box in transactions of its own, so one failing leaves the rest."""
    result = SweepResult()
    target, boxes = await pending.read()
    if target is None:
        return result
    deadline = target.deadline()
    for box in boxes:
        try:
            with no_tenant():
                async with session_factory() as session:
                    record = await update_record(session, box.machine_id, target.image)
                    await session.commit()
            told = None if record is None else record.notified_at
            action = due(target, now, told)
            if action == "none":
                continue
            if action == "flag":
                result.flagged.append(box.machine_id)
                continue
            assert deadline is not None
            first = False
            if told is None:
                with no_tenant():
                    async with session_factory() as session:
                        # One row per box and image: another process that got
                        # here first has sent the notice, so this one doesn't.
                        first = await record_notified(
                            session,
                            box.machine_id,
                            target.image,
                            target.severity,
                            deadline,
                            now,
                        )
                        if first:
                            await _record(
                                session,
                                ServerAuditAction.HOSTED_BOX_UPDATE_NOTIFIED,
                                box,
                                target,
                                deadline,
                            )
                        await session.commit()
            if first:
                result.notified.append(box.machine_id)
                try:
                    await notify(
                        owner_id=box.owner_id,
                        tenant_id=box.tenant_id,
                        severity=target.severity,
                        stop_at=deadline,
                    )
                except Exception as exc:
                    logger.error(
                        "Box update notice failed for machine %s (%s)",
                        box.machine_id,
                        type(exc).__name__,
                    )
            if action == "stop":
                with no_tenant():
                    async with session_factory() as session:
                        if await stop_for_update(session, box.machine_id, now):
                            await record_stopped(
                                session, box.machine_id, target.image, now
                            )
                            await _record(
                                session,
                                ServerAuditAction.HOSTED_BOX_UPDATE_STOPPED,
                                box,
                                target,
                                deadline,
                            )
                            result.stopped.append(box.machine_id)
                        await session.commit()
        except Exception as exc:
            logger.error(
                "Box update sweep failed for machine %s (%s)",
                box.machine_id,
                type(exc).__name__,
            )
    if result.flagged:
        logger.warning(
            "%d box(es) still awake on an older image past the update's deadline",
            len(result.flagged),
        )
    return result


def box_update_pass(
    session_factory: async_sessionmaker[AsyncSession],
    target: UpdateTarget | None,
    notify: NotifyOwner,
) -> Callable[[datetime], Awaitable[SweepResult]]:
    """The sweep as one step of the hosted sweep's pass (`after`): against the
    configured target and the boxes the scaler reports behind it."""
    pending = StoredPendingUpdates(session_factory, target)

    async def run(now: datetime) -> SweepResult:
        return await sweep_box_updates(session_factory, pending, notify, now)

    return run

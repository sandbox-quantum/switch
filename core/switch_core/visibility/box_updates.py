"""Deadlines for a box image update, and the stop that keeps them, never mid-reply.

The box operator updates a box's image only while it's asleep. A box that
sleeps on its own is moved then; one that stays awake would never be. So for
an update with a deadline, Core tells the owner `STOP_NOTICE` before it, and
from the deadline puts the box to sleep (`idle`), so the next message wakes it
as usual on the new image:

- `high` and `medium`: at the first `QUIET_SPELL` with no session running,
  the same signal the idle sleep reads (`controller_machine_idle`). Never
  while a turn runs.
- `critical`: as soon as no session is running; if one still is
  `CRITICAL_CUT_IN` past the deadline, stopped anyway, the one case that
  may cut in.
- `low`: no deadline; it waits for the box's next sleep.

The target (image and severity, from the configuration) and which awake
boxes still run an older image are the caller's.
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
from switch_core.gateway.cloud_controllers import controller_machine_idle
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

#: How long before an update's deadline the owner is told.
STOP_NOTICE = timedelta(hours=1)
#: High and medium: the box sleeps once it has been this long without a turn.
QUIET_SPELL = timedelta(minutes=10)
#: Critical: how long past the deadline a running turn is waited for before
#: the box is stopped anyway.
CRITICAL_CUT_IN = timedelta(minutes=15)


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


Due = Literal["none", "notify", "stop"]


def due(target: UpdateTarget, now: datetime, notified_at: datetime | None) -> Due:
    """What a box still awake on an older image is due now: its owner told
    from `STOP_NOTICE` before the deadline; from the deadline, a stop
    (`may_stop` decides whether now). `low`: never anything. The owner is
    told first, at a stop, if they weren't."""
    deadline = target.deadline()
    if deadline is None:
        return "none"
    if now >= deadline:
        return "stop"
    if notified_at is None and now >= deadline - STOP_NOTICE:
        return "notify"
    return "none"


def may_stop(target: UpdateTarget, machine: CloudMachine, now: datetime) -> bool:
    """Whether a box past its update's deadline may be put to sleep now,
    never mid-reply: for `high` and `medium`, once it has had `QUIET_SPELL`
    with no session running; for `critical`, as soon as none is, or
    regardless once `CRITICAL_CUT_IN` past the deadline."""
    deadline = target.deadline()
    if deadline is None or now < deadline:
        return False
    if target.severity == "critical":
        return now >= deadline + CRITICAL_CUT_IN or controller_machine_idle(
            machine, timedelta(0), now
        )
    return controller_machine_idle(machine, QUIET_SPELL, now)


async def stop_for_update(
    session: AsyncSession, machine_id: str, target: UpdateTarget, now: datetime
) -> bool:
    """Put an awake box past its update's deadline to sleep (`idle`), when
    `may_stop` allows, read again under the machine's lock:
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
        or not may_stop(target, machine, now)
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
    notified: list[str] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)
    # Past the deadline, not stopped yet: a turn running, or not quiet long
    # enough. Asked again next pass.
    waiting: list[str] = field(default_factory=list)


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
    """One pass over the boxes behind the current update. With a deadline
    (`critical`, `high`, `medium`), the owner is told from `STOP_NOTICE`
    before it, recorded first so the notice goes at most once per box and
    image, and the box stopped at the deadline (told first if it wasn't). A
    `low` update does nothing here: its boxes move on their next sleep.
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
                    # The type only: a notice's message names the person.
                    logger.error(
                        "Box update notice failed for machine %s (%s)",
                        box.machine_id,
                        type(exc).__name__,
                    )
            if action == "stop":
                with no_tenant():
                    async with session_factory() as session:
                        if await stop_for_update(session, box.machine_id, target, now):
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
                        else:
                            result.waiting.append(box.machine_id)
                        await session.commit()
        except Exception as exc:
            logger.error(
                "Box update sweep failed for machine %s (%s)",
                box.machine_id,
                type(exc).__name__,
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

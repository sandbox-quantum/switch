"""A box behind on a critical box image update never starts on the old image.

When a message would wake an asleep box that hasn't received a critical update
yet (by the stacked-urgency rule: a critical target Core has seen comes after
the image the box runs, or it runs none Core kept), Core holds the wake
(`cloud_machines.wake_held_at`) and asks the operator to move the box first
(`move_first` in its health answer). The hosted sweep wakes the box once it
reports a newer image, or after `CRITICAL_WAKE_HOLD` anyway, on the old image,
with an alert: nobody is left without their agents.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import CloudMachine
from switch_core.db.stores.box_update_store import SeenTarget, seen_targets
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineConflict,
    CloudMachineStore,
    idle_sleeping,
)
from switch_core.db.stores.hosted_pool_store import operator
from switch_core.observability.hosted import record_machine_event
from switch_core.tenant_context import no_tenant
from switch_core.visibility.alerts import Condition, Verdict, apply_alert, open_alerts
from switch_core.visibility.box_facts import BOX_KEY
from switch_core.visibility.box_identity import box_keyed_id_at
from switch_core.visibility.box_provision import box_namespace_for
from switch_core.visibility.box_rollback import STUCK_WAKE_HOLD
from switch_core.visibility.dependencies import process_keyed_id_key
from switch_core.visibility.keyed_id import KeyedIdKey

logger = logging.getLogger(__name__)

#: The longest a wake is held for the operator to move the box first.
CRITICAL_WAKE_HOLD = timedelta(minutes=2)


def behind_on_critical(
    seen: list[SeenTarget], running: str | None, target: str | None
) -> bool:
    """Whether a box running `running` is known to be behind a critical update
    Core has seen (`seen`, oldest first), up to and including the current
    target (`target`, its short digest; the newest seen when None): it runs
    one of those updates, and a critical one comes after it. A box whose image
    isn't known, or isn't one Core kept (a newer one, say), isn't held: there's
    nothing known to move it from. After a roll back to an earlier target,
    updates seen after it don't count."""
    if not isinstance(running, str):
        return False
    upto = len(seen)
    if target is not None:
        at = next((i for i, t in enumerate(seen) if t.digest == target), None)
        if at is not None:
            upto = at + 1
    window = seen[:upto]
    on = max(
        (i for i, t in enumerate(window) if running.startswith(t.digest)), default=None
    )
    if on is None:
        return False
    return any(t.severity == "critical" for t in window[on + 1 :])


#: What the operator reports when its rollout is on hold: nothing moves, so
#: holding a wake for a move would only end in a wake on the old image (and an
#: alert for every box, the rollout's own stop having paged already).
ROLLOUT_HOLDS = frozenset({"paused", "stopped_box_not_ready"})


async def rollout_on_hold(session: AsyncSession) -> bool:
    """Whether the operator last said its rollout is paused or stopped."""
    report = await operator(session)
    blocked = ((report.rollout if report is not None else None) or {}).get("blocked")
    return isinstance(blocked, list) and bool(ROLLOUT_HOLDS & set(blocked))


async def current_target(session: AsyncSession) -> str | None:
    """The operator's target as it last reported it (`sha256:` and 12 hex
    characters), or None."""
    report = await operator(session)
    short = ((report.rollout if report is not None else None) or {}).get("image")
    return f"sha256:{short}" if isinstance(short, str) else None


async def hold_for_critical(
    session: AsyncSession, machine: CloudMachine, now: datetime
) -> bool:
    """Called with the machine locked, just before a wake: whether to hold
    it, asleep, for the operator to move it first. Holds an asleep box
    behind on a critical update for up to `CRITICAL_WAKE_HOLD`; past that,
    the wake goes ahead on the old image, with an alert. The caller
    commits."""
    if not idle_sleeping(machine):
        return False
    running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get("image")
    target = await current_target(session)
    if (
        machine.rolled_back_target is not None
        and target is not None
        and target.startswith(f"sha256:{machine.rolled_back_target}")
    ):
        # Moved back from this target (it never came ready there): it runs
        # its old image until the target changes (`box_rollback`).
        machine.wake_held_at = None
        return False
    if await rollout_on_hold(session) or not behind_on_critical(
        await seen_targets(session), running, target
    ):
        machine.wake_held_at = None
        return False
    if machine.wake_held_at is None:
        machine.wake_held_at = now
        logger.info(
            "Box %s is behind on a critical update: its wake is held for the move.",
            machine.id,
        )
        return True
    # Held, or held past its time: the hosted sweep wakes it either way, and
    # raises the alert for the latter (`release_held_wakes`).
    return True


def _expired(machine_id: str) -> None:
    logger.error(
        "Box update ALERT: a box behind on a critical update wasn't moved within"
        " the hold; woken on its old image: machine=%s",
        machine_id,
    )


async def release_held_wakes(
    session_factory: async_sessionmaker[AsyncSession], now: datetime
) -> list[str]:
    """Each held wake, read again under its machine's lock: woken once the box
    runs a newer image, or once the hold has run out (on the old image, with
    an alert); let go if something else woke or held the box. The boxes
    woken."""
    with no_tenant():
        async with session_factory() as session:
            held = list(
                await session.scalars(
                    select(CloudMachine.id).where(
                        CloudMachine.wake_held_at.is_not(None)
                    )
                )
            )
            await session.commit()
    woken = []
    late: list[tuple[str, int]] = []
    store = CloudMachineStore()
    for machine_id in held:
        try:
            with no_tenant():
                async with session_factory() as session:
                    machine = await store.locked(session, machine_id)
                    if machine is None or machine.wake_held_at is None:
                        await session.commit()
                        continue
                    if not idle_sleeping(machine) or machine.state == "deleted":
                        machine.wake_held_at = None
                        await session.commit()
                        continue
                    if (
                        machine.stuck_at is not None
                        and now - machine.stuck_at <= STUCK_WAKE_HOLD
                    ):
                        # Stuck on its update: woken once moved back
                        # (`box_rollback`), not here.
                        await session.commit()
                        continue
                    running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get(
                        "image"
                    )
                    expired = False
                    if not await rollout_on_hold(session) and behind_on_critical(
                        await seen_targets(session),
                        running,
                        await current_target(session),
                    ):
                        if now - machine.wake_held_at < CRITICAL_WAKE_HOLD:
                            await session.commit()
                            continue
                        expired = True
                    machine.wake_held_at = None
                    try:
                        store.start(machine, now)
                    except CloudMachineConflict:
                        await session.commit()
                        continue
                    if expired:
                        machine.woken_old_at = now
                    generation = machine.box_generation or 0
                    record_machine_event(session, "woken", "message", machine.backend)
                    await session.commit()
                    woken.append(machine_id)
                    # Said, and alerted, only once the box was really woken.
                    if expired:
                        _expired(machine_id)
                        late.append((machine_id, generation))
        except Exception as exc:
            logger.error(
                "Held box wake failed for machine %s (%s)",
                machine_id,
                type(exc).__name__,
            )
    await _alerts(session_factory, late, now)
    return woken


async def _alerts(
    session_factory: async_sessionmaker[AsyncSession],
    late: list[tuple[str, int]],
    now: datetime,
) -> None:
    """A20 for each box just woken on its old image, and cleared for each box
    it's open for that is no longer behind on a critical update (moved at its
    next sleep). By box keyed id; without the keyed-id key, the log line is
    all there is."""
    key = process_keyed_id_key()
    if key is None:
        return
    for machine_id, generation in late:
        try:
            await apply_alert(
                session_factory,
                Verdict(
                    Condition.BOX_WOKEN_ON_OLD_IMAGE,
                    box_keyed_id_at(key, machine_id, generation),
                    True,
                    None,
                ),
                now,
            )
        except Exception:  # noqa: BLE001 -- the wake stands without it
            logger.exception("Could not raise a box woken-on-old-image alert")
    with no_tenant():
        async with session_factory() as session:
            open_now = await open_alerts(session, (Condition.BOX_WOKEN_ON_OLD_IMAGE,))
            if not open_now:
                await session.commit()
                return
            seen = await seen_targets(session)
            target = await current_target(session)
            machines = (
                await session.execute(
                    select(
                        CloudMachine.id,
                        CloudMachine.box_generation,
                        CloudMachine.heartbeat,
                    ).where(
                        CloudMachine.backend == "box", CloudMachine.state != "deleted"
                    )
                )
            ).all()
            await session.commit()
    by_box = {
        box_keyed_id_at(key, machine_id, generation or 0): heartbeat
        for machine_id, generation, heartbeat in machines
    }
    for alert in open_now:
        if alert.target_id in by_box:
            running = ((by_box[alert.target_id] or {}).get(BOX_KEY) or {}).get("image")
            if behind_on_critical(seen, running, target):
                continue
        try:
            await apply_alert(
                session_factory,
                Verdict(Condition.BOX_WOKEN_ON_OLD_IMAGE, alert.target_id, False, None),
                now,
            )
        except Exception:  # noqa: BLE001 -- cleared at the next sweep
            logger.exception("Could not clear a box woken-on-old-image alert")


async def held_namespaces(session: AsyncSession, key: KeyedIdKey) -> list[str]:
    """The namespaces of the boxes whose wake is held for a critical update's
    move: the operator moves these first."""
    rows = await session.execute(
        select(CloudMachine.id, CloudMachine.box_generation).where(
            CloudMachine.wake_held_at.is_not(None),
            CloudMachine.backend == "box",
            CloudMachine.state != "deleted",
        )
    )
    return sorted(
        box_namespace_for(box_keyed_id_at(key, machine_id, generation or 0))
        for machine_id, generation in rows.all()
    )

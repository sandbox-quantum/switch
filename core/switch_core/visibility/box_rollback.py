"""Boxes stuck on a box image update, and boxes the cluster had no room for.

The box operator checks every wake of a box on its update's target. A box
that never came ready there is **stuck**: the operator says so with its health
question (`stuck`), and moves it back to the image it ran before, once it's
asleep. Meanwhile Core:

- holds the box's wakes (`hold_for_stuck`), as for a critical update's move:
  the room is told the device is being updated and back in a minute, and the
  box stays asleep until it's moved back. A hold left that long
  (`STUCK_WAKE_HOLD`, the operator gone, say) lets the wake go ahead;
- puts a stuck box that is still awake to sleep, so it can be moved.

Once the operator says it moved a box back (`rolled_back`), Core clears the
error it left the box in, so the owner isn't left on "try again", and wakes it
only if a wake waited for it (a message, its owner): boxes nobody is using
stay asleep on the old image, so a large rollback never wakes them all at
once. A box rolled back from a critical update is listed in the Alerts tab
(`BOX_HELD_BACK_ON_CRITICAL`, count and boxes) until it runs that target or a
newer one, whatever the rollout's target is by then.

What the operator couldn't move back is said in two ways: boxes moved back
that didn't come ready on the old image either, or that had nothing to go
back to, as one alert for the target with a count and the boxes
(`BOX_ROLLBACK_FAILED`, paging); and a box that came ready on the target
before it failed, which isn't moved back automatically (the new image may
have changed its disk), as one warning for that box
(`BOX_STUCK_LEFT_FOR_A_PERSON`).

**No room** isn't a bad image: the operator holds its rollout while any box it
moved is waiting for room (a capacity pause, `ROLLOUT_CAPACITY_PAUSE`,
paging), and Core retries each such start itself (`retry_no_room`): after 10,
30 and 60 minutes, then hourly, for a day, on whatever image it has (the
new one). When the retries run out, a warning for the box
(`BOX_NO_ROOM_GAVE_UP`) and plain words for its owner.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import CloudMachine
from switch_core.db.stores.box_update_store import seen_targets
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineConflict,
    CloudMachineStore,
    idle_sleeping,
)
from switch_core.observability.hosted import (
    record_box_rollback,
    record_box_rollback_seconds,
    record_machine_event,
)
from switch_core.tenant_context import no_tenant
from switch_core.visibility.alerts import Condition, Verdict, apply_alert, open_alerts
from switch_core.visibility.box_facts import BOX_KEY
from switch_core.visibility.box_identity import box_keyed_id_at
from switch_core.visibility.box_provision import box_namespace_for
from switch_core.visibility.keyed_id import KeyedIdKey

logger = logging.getLogger(__name__)

#: A stuck box's wake is held this long at most, for the operator to move it
#: back: past it (the operator gone, say), the wake goes ahead.
STUCK_WAKE_HOLD = timedelta(minutes=30)
#: The errors Core (or the box scaler) leaves a failed box start in, and
#: clears once the box is moved back.
OWN_ERRORS = frozenset(
    {"no_room", "machine_connect_timeout", "machine_needs_attention", "box_not_made"}
)
NO_ROOM = "no_room"
#: When Core retries a start the cluster had no room for, after the first
#: failure: 10, 30 and 60 minutes, then every hour, for a day.
NO_ROOM_RETRIES = (
    timedelta(minutes=10),
    timedelta(minutes=30),
    timedelta(minutes=60),
    *(timedelta(hours=1) for _ in range(23)),
)
#: What its owner reads once the retries have run out.
NO_ROOM_GAVE_UP = (
    "There's no room in the cloud to start your device right now. Switch kept "
    "trying for a day. Press Retry to try again, or ask your administrator."
)
#: The most boxes an alert lists (`boxes`).
MAX_LISTED = 50
#: The heartbeat key the box scaler's "waiting for room" is kept under
#: (`gateway.cloud_controllers.ROOM_KEY`).
_ROOM_KEY = "waiting_for_room"


def hold_for_stuck(machine: CloudMachine, now: datetime) -> bool:
    """Called with the machine locked, just before a wake: whether to hold it,
    asleep, because the operator said it's stuck on its update's target and
    will move it back. The wake is remembered (`wake_held_at`): the box is
    woken once moved back. The caller commits."""
    if machine.stuck_at is None or not idle_sleeping(machine):
        return False
    if now - machine.stuck_at > STUCK_WAKE_HOLD:
        return False
    if machine.wake_held_at is None:
        machine.wake_held_at = now
        logger.info(
            "Box %s is stuck on its update: its wake waits for the move back.",
            machine.id,
        )
    return True


def _running_sessions(machine: CloudMachine) -> bool:
    """Whether any of the box's controllers last said a session runs."""
    controllers = (machine.heartbeat or {}).get("controllers") or {}
    return isinstance(controllers, dict) and any(
        isinstance(c, dict) and (c.get("sessions_running") or 0) > 0
        for c in controllers.values()
    )


def gave_up_no_room(machine: CloudMachine) -> bool:
    """Core retried the box's start through its whole schedule and gave up
    (its owner was told and the box warned of, A26)."""
    return (
        machine.error_code == NO_ROOM
        and machine.no_room_retry_at is None
        and (machine.no_room_retries or 0) > len(NO_ROOM_RETRIES)
    )


def no_room(machine: CloudMachine) -> bool:
    """The box still waits for room: the cluster had none for its start, now
    or at its last start, or Core has a retry of it pending (a retry clears
    the error for a moment, and that's no room found yet). Not once Core gave
    up its retries, and not a box nothing is starting (asleep with no error):
    neither waits for room any longer, so neither holds the rollout's
    capacity pause."""
    if machine.state == "deleted" or gave_up_no_room(machine):
        return False
    if machine.error_code == NO_ROOM:
        return True
    if machine.desired_state != "running":
        return False
    if machine.no_room_retry_at is not None:
        return True
    marked = (machine.heartbeat or {}).get(_ROOM_KEY)
    return isinstance(marked, dict) and marked.get("revision") == machine.revision


@dataclass
class RollbackReport:
    """What the operator said with its health question, by box namespace."""

    image: str  # the target's short digest (12 hex)
    stuck: frozenset[str] = frozenset()
    rolled_back: frozenset[str] = frozenset()
    rollback_failed: frozenset[str] = frozenset()
    left_for_a_person: frozenset[str] = frozenset()
    capacity_pause: bool | None = None
    # Whether the operator said its stuck boxes and those left for a person at
    # all (an operator from before, or one asking whether Core takes them,
    # doesn't): only then is a box no longer listed cleared.
    says_stuck: bool = False
    says_left: bool = False
    # The boxes Core found waiting for room, of those it was asked about.
    found_no_room: list[str] = field(default_factory=list)


def _wake_if_waited(
    store: CloudMachineStore,
    session: AsyncSession,
    machine: CloudMachine,
    now: datetime,
) -> None:
    """Let go of a held wake: the box is woken only if a message or its owner
    waited for it and it's still asleep as idle, never one its owner stopped,
    turned off, retained, deleted or left in an error. The caller holds its
    lock."""
    waited = machine.wake_held_at is not None
    machine.wake_held_at = None
    if (
        not waited
        or machine.state in ("deleted", "error")
        or not idle_sleeping(machine)
    ):
        return
    try:
        store.start(machine, now)
        record_machine_event(session, "woken", "rolled_back", machine.backend)
    except CloudMachineConflict:
        pass


async def apply_rollback_report(
    session: AsyncSession,
    key: KeyedIdKey,
    report: RollbackReport,
    machines: Mapping[str, CloudMachine],
    now: datetime,
) -> None:
    """Act on what the operator said (`machines`: those of its namespaces Core
    found, by namespace, as `box_namespaces` read them). Each box read again
    under its lock. The caller commits."""
    store = CloudMachineStore()
    for ns in sorted(report.stuck):
        found = machines.get(ns)
        if found is None:
            continue
        machine = await store.locked(session, found.id)
        if machine is None or machine.state == "deleted":
            continue
        if machine.stuck_at is None:
            machine.stuck_at = now
            record_box_rollback(session, "stuck")
        if machine.desired_state == "running" and not _running_sessions(machine):
            # Awake and never ready on the target (a crash loop may still read as
            # up between restarts): asleep, so it can be moved. Never while one
            # of its controllers says a session runs.
            store.stop(machine, "idle", now)
    if report.says_stuck:
        # A box no longer listed as stuck (moved back below, left for a person,
        # come ready, or the target changed) isn't held any longer.
        for machine in await session.scalars(
            select(CloudMachine).where(
                CloudMachine.stuck_at.is_not(None), CloudMachine.state != "deleted"
            )
        ):
            if (
                box_namespace_for(
                    box_keyed_id_at(key, machine.id, machine.box_generation or 0)
                )
                not in report.stuck | report.rolled_back
            ):
                held = await store.locked(session, machine.id)
                if held is not None and held.stuck_at is not None:
                    held.stuck_at = None
                    _wake_if_waited(store, session, held, now)
    for ns in sorted(report.rolled_back):
        found = machines.get(ns)
        if found is None:
            continue
        machine = await store.locked(session, found.id)
        if machine is None or machine.state == "deleted":
            continue
        if machine.rolled_back_target == report.image and machine.stuck_at is None:
            continue  # said before
        if machine.stuck_at is not None:
            record_box_rollback_seconds(
                session, (now - machine.stuck_at).total_seconds()
            )
        record_box_rollback(session, "rolled_back")
        machine.stuck_at = None
        machine.rolled_back_at = now
        machine.rolled_back_target = report.image
        if machine.state == "error" and machine.error_code in OWN_ERRORS:
            # The start that failed was on the target: nothing for its owner
            # to retry. Asleep on the old image, as any box asleep.
            machine.state = "stopped"
            machine.error = None
            machine.error_code = None
            if machine.desired_state == "running" or machine.stop_reason is None:
                machine.desired_state = "stopped"
                machine.stop_reason = "idle"
        _wake_if_waited(store, session, machine, now)
    report.found_no_room = sorted(
        ns for ns, machine in machines.items() if no_room(machine)
    )


async def rollback_alerts(
    session_factory: async_sessionmaker[AsyncSession],
    key: KeyedIdKey,
    report: RollbackReport,
    machines: Mapping[str, CloudMachine],
    now: datetime,
) -> None:
    """What the operator said, marked and raised: the boxes whose rollback
    failed (kept on the box, `rollback_failed_at`, for its target's one alert),
    each box left for a person (a warning each), and the capacity pause. Never
    raises."""
    try:
        store = CloudMachineStore()
        with no_tenant():
            async with session_factory() as session:
                for ns in sorted(report.rollback_failed):
                    found = machines.get(ns)
                    if found is None:
                        continue
                    machine = await store.locked(session, found.id)
                    if machine is not None and machine.rollback_failed_at is None:
                        machine.rollback_failed_at = now
                        machine.rolled_back_target = report.image
                        machine.rolled_back_at = machine.rolled_back_at or now
                        record_box_rollback(session, "rollback_failed")
                await session.commit()
        left = {
            box_keyed_id_at(key, machines[ns].id, machines[ns].box_generation or 0)
            for ns in report.left_for_a_person
            if ns in machines
        }
        for target in sorted(left):
            await apply_alert(
                session_factory,
                Verdict(Condition.BOX_STUCK_LEFT_FOR_A_PERSON, target, True, None),
                now,
            )
        with no_tenant():
            async with session_factory() as session:
                open_now = await open_alerts(
                    session, (Condition.BOX_STUCK_LEFT_FOR_A_PERSON,)
                )
                await session.commit()
        for alert in open_now if report.says_left else []:
            if alert.target_id not in left:
                await apply_alert(
                    session_factory,
                    Verdict(
                        Condition.BOX_STUCK_LEFT_FOR_A_PERSON,
                        alert.target_id,
                        False,
                        None,
                    ),
                    now,
                )
        if report.capacity_pause is not None:
            await apply_alert(
                session_factory,
                Verdict(
                    Condition.ROLLOUT_CAPACITY_PAUSE,
                    report.image,
                    report.capacity_pause,
                    float(len(report.found_no_room)),
                ),
                now,
            )
            # A pause for an earlier target is over: the operator moved on.
            with no_tenant():
                async with session_factory() as session:
                    paused = await open_alerts(
                        session, (Condition.ROLLOUT_CAPACITY_PAUSE,)
                    )
                    await session.commit()
            for alert in paused:
                if alert.target_id != report.image:
                    await apply_alert(
                        session_factory,
                        Verdict(
                            Condition.ROLLOUT_CAPACITY_PAUSE,
                            alert.target_id,
                            False,
                            None,
                        ),
                        now,
                    )
    except Exception:  # noqa: BLE001 -- the report stands without them
        logger.exception("Could not raise or clear a box rollback alert")


def _behind(seen: list[str], running: str | None, target: str) -> bool:
    """Whether a box running `running` is still behind `target` (short digests,
    oldest first in `seen`): it runs neither the target nor a later one."""
    if running is None:
        return True
    at = next((i for i, digest in enumerate(seen) if digest[7:] == target), None)
    if at is None:
        return not running.startswith(f"sha256:{target}")
    return not any(running.startswith(digest) for digest in seen[at:])


@dataclass(frozen=True)
class RollbackLists:
    """The boxes each per-target rollback alert names now, by keyed id: those
    whose rollback failed, and those held back on a critical update."""

    failed: dict[str, list[str]]
    held_back: dict[str, list[str]]

    def live(
        self,
    ) -> tuple[dict[tuple[str, str], float], dict[tuple[str, str], list[str]]]:
        """As the Alerts tab takes them: figures and boxes by (condition, target)."""
        figures: dict[tuple[str, str], float] = {}
        boxes: dict[tuple[str, str], list[str]] = {}
        for condition, lists in (
            (Condition.BOX_ROLLBACK_FAILED, self.failed),
            (Condition.BOX_HELD_BACK_ON_CRITICAL, self.held_back),
        ):
            for target, ids in lists.items():
                figures[(condition.value, target)] = float(len(ids))
                boxes[(condition.value, target)] = sorted(ids)[:MAX_LISTED]
        return figures, boxes


async def rollback_lists(session: AsyncSession, key: KeyedIdKey) -> RollbackLists:
    """Read the boxes the rollback alerts name now (`RollbackLists`)."""
    seen = await seen_targets(session)
    critical = {t.digest[7:] for t in seen if t.severity == "critical"}
    digests = [t.digest for t in seen]
    rows = await session.scalars(
        select(CloudMachine).where(
            CloudMachine.rolled_back_at.is_not(None), CloudMachine.state != "deleted"
        )
    )
    failed: dict[str, list[str]] = {}
    held_back: dict[str, list[str]] = {}
    for machine in rows:
        target = machine.rolled_back_target or ""
        keyed = box_keyed_id_at(key, machine.id, machine.box_generation or 0)
        if machine.rollback_failed_at is not None:
            failed.setdefault(target, []).append(keyed)
        running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get("image")
        if target in critical and _behind(digests, running, target):
            held_back.setdefault(target, []).append(keyed)
    return RollbackLists(failed, held_back)


async def rollback_sweep(
    session_factory: async_sessionmaker[AsyncSession],
    key: KeyedIdKey | None,
    now: datetime,
) -> None:
    """Each hosted sweep: a box past its rollback (it runs its target or a
    newer one, or came ready after a failed rollback) is cleared of its marks,
    and the per-target alerts follow the lists: open while a box is listed,
    whatever the rollout's target is now, cleared once none is. Never raises."""
    if key is None:
        return
    try:
        with no_tenant():
            async with session_factory() as session:
                seen = await seen_targets(session)
                digests = [t.digest for t in seen]
                for machine in await session.scalars(
                    select(CloudMachine)
                    .where(CloudMachine.rolled_back_at.is_not(None))
                    .with_for_update(skip_locked=True)
                ):
                    running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get(
                        "image"
                    )
                    # Seen up since it was moved back: ready, at a start Core saw
                    # after then. The image a box asleep last reported is stale
                    # (it still names the target it was stuck on).
                    up_since = (
                        machine.state == "ready"
                        and machine.running_observed_at is not None
                        and machine.rolled_back_at is not None
                        and machine.running_observed_at > machine.rolled_back_at
                    )
                    if machine.state == "deleted" or (
                        up_since
                        and not _behind(
                            digests, running, machine.rolled_back_target or ""
                        )
                    ):
                        machine.rolled_back_at = None
                        machine.rolled_back_target = None
                        machine.rollback_failed_at = None
                    elif (
                        machine.rollback_failed_at is not None
                        and machine.state == "ready"
                        and machine.running_observed_at is not None
                        and machine.running_observed_at > machine.rollback_failed_at
                    ):
                        machine.rollback_failed_at = None
                await session.commit()
                lists = await rollback_lists(session, key)
                open_now = await open_alerts(
                    session,
                    (
                        Condition.BOX_ROLLBACK_FAILED,
                        Condition.BOX_HELD_BACK_ON_CRITICAL,
                    ),
                )
                await session.commit()
        wanted = {
            (Condition.BOX_ROLLBACK_FAILED, target): len(ids)
            for target, ids in lists.failed.items()
        } | {
            (Condition.BOX_HELD_BACK_ON_CRITICAL, target): len(ids)
            for target, ids in lists.held_back.items()
        }
        for (condition, target), count in sorted(wanted.items()):
            await apply_alert(
                session_factory, Verdict(condition, target, True, float(count)), now
            )
        for alert in open_now:
            if (alert.condition, alert.target_id) not in wanted:
                await apply_alert(
                    session_factory,
                    Verdict(alert.condition, alert.target_id, False, None),
                    now,
                )
    except Exception:  # noqa: BLE001 -- the next sweep tries again
        logger.exception("Could not bring the box rollback alerts up to date")


async def _clear_given_up(
    session_factory: async_sessionmaker[AsyncSession], key: KeyedIdKey, now: datetime
) -> None:
    """Clear each no-room warning (A26) whose box no longer waits for room:
    started since, retried by its owner, or gone. Never raises."""
    try:
        with no_tenant():
            async with session_factory() as session:
                open_now = await open_alerts(session, (Condition.BOX_NO_ROOM_GAVE_UP,))
                if not open_now:
                    await session.commit()
                    return
                waiting = {
                    box_keyed_id_at(key, machine_id, generation or 0)
                    for machine_id, generation in (
                        await session.execute(
                            select(CloudMachine.id, CloudMachine.box_generation).where(
                                CloudMachine.backend == "box",
                                CloudMachine.state != "deleted",
                                CloudMachine.error_code == NO_ROOM,
                            )
                        )
                    ).all()
                }
                await session.commit()
        for alert in open_now:
            if alert.target_id not in waiting:
                await apply_alert(
                    session_factory,
                    Verdict(
                        Condition.BOX_NO_ROOM_GAVE_UP, alert.target_id, False, None
                    ),
                    now,
                )
    except Exception:  # noqa: BLE001 -- the next sweep tries again
        logger.exception("Could not clear a box no-room warning")


async def retry_no_room(
    session_factory: async_sessionmaker[AsyncSession],
    key: KeyedIdKey | None,
    now: datetime,
) -> list[str]:
    """Core's own retries of box starts the cluster had no room for: each box
    in `error` with `no_room` is retried on its schedule (`NO_ROOM_RETRIES`),
    on whatever image it has. Past the last, its owner is told in plain words
    and the box gets a warning. A box that has started since is cleared of
    its schedule. The boxes retried."""
    retried: list[str] = []
    gave_up: list[CloudMachine] = []
    store = CloudMachineStore()
    with no_tenant():
        async with session_factory() as session:
            ids = list(
                await session.scalars(
                    select(CloudMachine.id).where(
                        CloudMachine.backend == "box",
                        CloudMachine.state != "deleted",
                        (CloudMachine.error_code == NO_ROOM)
                        | CloudMachine.no_room_retry_at.is_not(None),
                    )
                )
            )
            await session.commit()
    for machine_id in ids:
        with no_tenant():
            async with session_factory() as session:
                machine = await store.locked(session, machine_id)
                if machine is None:
                    await session.commit()
                    continue
                if machine.error_code != NO_ROOM:
                    if (
                        machine.state == "ready"
                        or machine.error_code is not None
                        or machine.desired_state != "running"
                    ):
                        # Started, failed for another reason, or asleep (a
                        # stop someone made, kept by the retry): done here.
                        machine.no_room_retry_at = None
                        machine.no_room_retries = None
                    await session.commit()
                    continue
                done = machine.no_room_retries or 0
                if machine.no_room_retry_at is None:
                    if done >= len(NO_ROOM_RETRIES):
                        await session.commit()
                        continue  # given up: its owner's Retry starts again
                    machine.no_room_retry_at = now + NO_ROOM_RETRIES[done]
                    await session.commit()
                    continue
                if now < machine.no_room_retry_at:
                    await session.commit()
                    continue
                done += 1
                machine.no_room_retries = done
                if done > len(NO_ROOM_RETRIES):
                    machine.no_room_retry_at = None
                    machine.error = NO_ROOM_GAVE_UP
                    gave_up.append(machine)
                    await session.commit()
                    continue
                machine.no_room_retry_at = (
                    now + NO_ROOM_RETRIES[done] if done < len(NO_ROOM_RETRIES) else now
                )
                # Wanted running again, and the error cleared, as its owner's
                # Retry does; a stop someone made is left as it is.
                store.retry(machine, now)
                machine.error_code = None
                record_box_rollback(session, "no_room_retry")
                await session.commit()
                retried.append(machine_id)
    if key is not None:
        await _clear_given_up(session_factory, key, now)
        for machine in gave_up:
            try:
                await apply_alert(
                    session_factory,
                    Verdict(
                        Condition.BOX_NO_ROOM_GAVE_UP,
                        box_keyed_id_at(key, machine.id, machine.box_generation or 0),
                        True,
                        float(len(NO_ROOM_RETRIES)),
                    ),
                    now,
                )
            except Exception:  # noqa: BLE001 -- the owner's words stand
                logger.exception("Could not raise a box no-room warning")
    return retried

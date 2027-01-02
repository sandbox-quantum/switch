"""The batched hosted sweeps decide exactly what the per-box ones did.

The lifecycle sweep and the box image update now read what their decisions
rest on once for every box, rather than box by box. This keeps a verbatim
copy of the per-box code they replaced (`_old_*` below) and runs both over
the same randomised boxes, turns and update records:

- the reads, side by side on one database: what each machine serves, each
  box's turns, which owners are suspended, and which boxes are behind;
- the sweeps, on two copies of the same world built from the same seed (one
  swept by the old code, one by the new), compared box by box: every
  machine's state afterwards, every update record, every notice, and what
  each pass said it did.

Against real Postgres.
"""

from __future__ import annotations

import logging
import random
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.suspension import owner_is_suspended, suspended_among
from switch_core.db.audit import ServerAuditAction
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentSessionActivityItem,
    CloudMachine,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.box_update_store import (
    BoxUpdateRecord,
    claim_email,
    owed_wakes,
    owed_wakes_elsewhere,
    record_notified,
    record_stopped,
    restart_deadlines,
    seen_targets,
    update_record,
)
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineStore,
    WorkspaceOnMachine,
    admin_stopped,
    bump_revision,
    ever_hosted,
    idle_sleeping,
    managed_agent_ids,
    onboarding,
    workspaces_on,
    workspaces_on_many,
)
from switch_core.db.stores.hosted_pool_store import operator
from switch_core.gateway.cloud_controllers import (
    GIVEN_UP,
    LATE_GRACE,
    controller_machine_idle,
    given_up,
)
from switch_core.gateway.dependencies import current_telemetry
from switch_core.gateway.hosted_controller import (
    QUEUED_TIMEOUT,
    _connect_timed_out,
    _errored_unclaimed,
    _idle_stops,
    _needs_sweep,
    _report_failure,
    _retention_lapsed,
    _revoke_box_controllers,
    _start_timed_out,
    _sweep_lifecycles,
)
from switch_core.observability.hosted import record_machine_event
from switch_core.telemetry import emit_after_commit
from switch_core.telemetry.people import as_person
from switch_core.tenant_context import no_tenant, tenant_scope
from switch_core.visibility.box_facts import BOX_KEY
from switch_core.visibility.box_identity import box_keyed_id_at
from switch_core.visibility.box_provision import box_namespace_for
from switch_core.visibility.box_rollback import retry_no_room, rollback_sweep
from switch_core.visibility.box_updates import (
    CUT_IN,
    NOTICE_STALE,
    STOP_NOTICE,
    TURN_STALE,
    Due,
    NotifyOwner,
    Pending,
    PendingBox,
    StopLimits,
    StoredPendingUpdates,
    SweepResult,
    TurnActivity,
    UpdateTarget,
    _record,
    _seen,
    _with_seen_urgency,
    box_target,
    digest_of,
    due,
    generation_of,
    may_stop,
    operator_target,
    pending_updates,
    quiet,
    rollout_generation,
    stop_at,
    stop_for_update,
    sweep_box_updates,
    turn_activities,
    wake_after_update,
)
from switch_core.visibility.critical_wake import release_held_wakes
from switch_core.visibility.dependencies import process_keyed_id_key
from tests.conftest import RLSHarness
from tests.switch_core.hosted_machine_helpers import (
    add_tenant,
    add_workspace,
    link_controller,
    place_managed_agent,
)

logger = logging.getLogger(__name__)

SEEDS = [11, 23, 37, 41]
BOXES = 30
OLD_DIGEST = "sha256:" + "a" * 64


# ── The per-box code, as it stood before the batching: main's, with #2775 (verbatim) ──


async def _old_turn_activity(
    session_factory: async_sessionmaker[AsyncSession], machine_id: str, now: datetime
) -> TurnActivity:
    """Whether a turn runs on the box's agents, in every workspace it serves,
    and when one last changed. A turn left `running` for `TURN_STALE` isn't
    counted as running, only as the last activity."""
    running = False
    last_at: datetime | None = None
    for workspace in await workspaces_on(session_factory, machine_id):
        with tenant_scope(workspace.tenant_id):
            async with session_factory() as session:
                agents = await managed_agent_ids(session, workspace.controller_id)
                if not agents:
                    continue
                turns = select(AgentSessionActivityItem).where(
                    AgentSessionActivityItem.tenant_id == workspace.tenant_id,
                    AgentSessionActivityItem.agent_id.in_(agents),
                    AgentSessionActivityItem.kind == "turn",
                )
                latest = await session.scalar(
                    select(func.max(turns.subquery().c.updated_at))
                )
                busy = await session.scalar(
                    select(func.count()).select_from(
                        turns.where(
                            AgentSessionActivityItem.status.in_(("queued", "running")),
                            AgentSessionActivityItem.updated_at > now - TURN_STALE,
                        ).subquery()
                    )
                )
                await session.commit()
        running = running or bool(busy)
        if latest is not None and (last_at is None or latest > last_at):
            last_at = latest
    return TurnActivity(running, last_at)


async def _old_behind(pending: StoredPendingUpdates, now: datetime) -> Pending:
    reported = await operator_target(pending.session_factory, now)
    held = reported.held
    movable = reported.movable if pending.key is not None else None
    target = pending._target(reported)
    if reported.silent != pending._was_silent[0]:
        pending._was_silent[0] = reported.silent
        if reported.silent:
            logger.warning(
                "The box operator isn't saying which boxes it would move"
                " (quiet, or reporting without them): no box is stopped for"
                " an update until it does."
            )
        else:
            logger.info("The box operator names its movable boxes again.")
    if reported.silent:
        # Nothing stopped: no box is known to be movable. Wakes still owed
        # for the target still go.
        return Pending(target, [], True, silent=True)
    if target is None:
        return Pending(None, [], False)
    with no_tenant():
        async with pending.session_factory() as session:
            rows = (
                await session.execute(
                    select(
                        CloudMachine.id,
                        CloudMachine.owner_id,
                        CloudMachine.heartbeat,
                        CloudMachine.box_generation,
                    ).where(
                        CloudMachine.backend == "box",
                        CloudMachine.state != "deleted",
                        CloudMachine.desired_state == "running",
                    )
                )
            ).all()
            await session.commit()
    behind: list[PendingBox] = []
    for machine_id, owner_id, heartbeat, generation in rows:
        running = ((heartbeat or {}).get(BOX_KEY) or {}).get("image")
        if not isinstance(running, str) or target.runs(running):
            continue
        if movable is not None and pending.key is not None:
            namespace = box_namespace_for(
                box_keyed_id_at(pending.key, machine_id, generation or 0)
            )
            if namespace not in movable:
                continue  # its turn hasn't come: stopping it moves nothing
        served = await workspaces_on(pending.session_factory, machine_id)
        if served:
            behind.append(
                PendingBox(
                    machine_id,
                    owner_id,
                    served[0].tenant_id,
                    movable is not None and pending.key is not None,
                    running,
                )
            )
    return Pending(target, behind, held)


async def _old_notify_if_due(
    session_factory: async_sessionmaker[AsyncSession],
    box: PendingBox,
    target: UpdateTarget,
    record: BoxUpdateRecord | None,
    generation: int,
    notify: NotifyOwner,
    now: datetime,
    result: SweepResult,
) -> Due:
    """Tell the owner of the stop an update's deadline brings, once, when
    due and the update tells owners: recorded first, so the notice goes at
    most once per box and image. At the deadline, one never told is told
    first. `target` is as the box's deadline counts it (`box_target`), and
    `record` what was done about its update so far."""
    told = None if record is None else record.notified_at
    action = due(target, now, told)
    if action != "notify":
        return action
    # The stop the notice is for: the deadline, or an hour from now if that's
    # later; for critical, within `CUT_IN` (when a running reply is cut).
    deadline = (
        max(target.deadline(), now + STOP_NOTICE)
        if target.tells_owners()
        else now + CUT_IN
    )
    with no_tenant():
        async with session_factory() as session:
            # The notice time, which the stop counts from, recorded once per
            # box, image and generation: another process that got here first
            # has recorded it, so this one doesn't.
            first = await record_notified(
                session,
                box.machine_id,
                target.image,
                target.severity,
                deadline,
                now,
                generation=generation,
                stale_before=now - NOTICE_STALE,
            )
            # The email, only for an update that tells owners (`high`, `low`),
            # and once per box and image, as ever: a notice time set again
            # (after a hold, or a stale one) sends nothing more.
            email = (
                first
                and target.tells_owners()
                and await claim_email(session, box.machine_id, target.image, now)
            )
            if email:
                await _record(
                    session,
                    ServerAuditAction.HOSTED_BOX_UPDATE_NOTIFIED,
                    box,
                    target,
                    deadline,
                )
            await session.commit()
    if email:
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
    return action


async def _old_sweep_box_updates(
    session_factory: async_sessionmaker[AsyncSession],
    pending: Any,
    turns_of: Any,
    notify: NotifyOwner,
    now: datetime,
    limits: StopLimits = StopLimits(),
) -> SweepResult:
    """One pass over the boxes behind the current update: each put to sleep
    when its update allows (the module's rules) and `limits` has room, its
    owner told first where a deadline brings the stop, then every box put
    to sleep for the update woken once it runs the new image. A notice that
    fails is logged, never retried, and never holds the stop. Each box in
    transactions of its own, so one failing leaves the rest."""
    result = SweepResult()
    # Wakes held for a critical update's move first go before anything else.
    result.woken.extend(await release_held_wakes(session_factory, now))
    # The automatic rollback's marks and alerts, and Core's own retries of
    # starts the cluster had no room for (`box_rollback`).
    key = process_keyed_id_key()
    await rollback_sweep(session_factory, key, now)
    await retry_no_room(session_factory, key, now)
    found = await pending.read(now)
    target = found.target
    if target is None:
        return result
    left: dict[str, float] = {
        "quiet": limits.quiet,
        "deadline": limits.deadline,
        "critical": float("inf") if limits.critical is None else limits.critical,
    }
    if found.held and not found.silent:
        # Nothing is stopped while the operator holds its rollout: it wouldn't
        # move them. Nor does the hold use up anyone's time: each box's turn
        # and notice start again once it goes on.
        with no_tenant():
            async with session_factory() as session:
                await restart_deadlines(session, target.image)
                await session.commit()
    generation = await rollout_generation(session_factory, target)
    seen = await _seen(session_factory, target, now)
    target = _with_seen_urgency(target, seen)
    for box in [] if found.held else found.boxes:
        try:
            with no_tenant():
                async with session_factory() as session:
                    record = await update_record(
                        session,
                        box.machine_id,
                        target.image,
                        generation=generation,
                        stale_before=now - NOTICE_STALE,
                    )
                    await session.commit()
            mine = await box_target(
                session_factory,
                box,
                target,
                pending_updates(seen, target, box.running),
                record,
                generation,
                now,
            )
            action = await _old_notify_if_due(
                session_factory, box, mine, record, generation, notify, now, result
            )
            # What was read so far only skips a box: the stop itself is
            # decided on fresh reads under the box's lock (`decide`).
            past = action == "stop"
            if mine.severity == "critical":
                over = not left["critical"]
            else:
                over = (not past and not left["quiet"]) or (
                    past and not (left["quiet"] or left["deadline"])
                )
            if over:
                result.waiting.append(box.machine_id)  # over this sweep's limit
                continue
            decided: dict[str, Any] = {}

            async def decide(machine: CloudMachine, box: PendingBox = box) -> bool:
                if (
                    machine.woken_old_at is not None
                    and now - machine.woken_old_at < CUT_IN
                ):
                    # Woken on its old image when a held wake ran out: its
                    # message gets its reply before the box is stopped again.
                    return False
                if not await pending.still_pending(machine, target, now):
                    return False
                # One fresh read, nothing written: the generation, the box's
                # update record and the updates seen.
                with no_tenant():
                    async with session_factory() as fresh:
                        fresh_generation = generation_of(await operator(fresh), target)
                        record = await update_record(
                            fresh,
                            box.machine_id,
                            target.image,
                            generation=fresh_generation,
                            stale_before=now - NOTICE_STALE,
                        )
                        fresh_seen = await seen_targets(fresh)
                        await fresh.commit()
                running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get("image")
                target_now = _with_seen_urgency(target, fresh_seen)
                mine = await box_target(
                    session_factory,
                    box,
                    target_now,
                    pending_updates(fresh_seen, target_now, running),
                    record,
                    fresh_generation,
                    now,
                )
                told = None if record is None else record.notified_at
                turns = await turns_of(box.machine_id, now)
                at_deadline = may_stop(mine, turns, now, told)
                budget = (
                    "critical"
                    if mine.severity == "critical"
                    else "deadline"
                    if at_deadline
                    else "quiet"
                )
                decided.update(mine=mine, budget=budget, told=told)
                return bool(left[budget]) and (
                    at_deadline or quiet(machine, turns, now)
                )

            with no_tenant():
                async with session_factory() as session:
                    if await stop_for_update(session, box.machine_id, decide, now):
                        await record_stopped(
                            session, box.machine_id, target.image, target.severity, now
                        )
                        await _record(
                            session,
                            ServerAuditAction.HOSTED_BOX_UPDATE_STOPPED,
                            box,
                            target,
                            stop_at(decided["mine"], action, now, decided["told"]),
                        )
                        record_machine_event(session, "stopped", "update", "box")
                        result.stopped.append(box.machine_id)
                        left[decided["budget"]] -= 1
                    else:
                        result.waiting.append(box.machine_id)
                    await session.commit()
        except Exception as exc:
            logger.error(
                "Box update sweep failed for machine %s (%s)",
                box.machine_id,
                type(exc).__name__,
            )
    if not (left["quiet"] and left["deadline"] and left["critical"]):
        logger.info(
            "Box update sweep reached its stop limit (%d quiet, %d at a deadline);"
            " the rest wait for the next sweep.",
            limits.quiet,
            limits.deadline,
        )
    # Boxes stopped for this target, then those stopped for one it replaced:
    # each woken once it runs this target or the one it was stopped for, so a
    # box stopped for an update isn't left asleep when another follows it.
    with no_tenant():
        async with session_factory() as session:
            owed = [(m, target.image) for m in await owed_wakes(session, target.image)]
            owed += await owed_wakes_elsewhere(session, target.image)
            await session.commit()
    tried: set[str] = set()
    for machine_id, _ in owed:
        if machine_id in tried:
            continue
        tried.add(machine_id)
        try:
            with no_tenant():
                async with session_factory() as session:
                    if await wake_after_update(session, machine_id, target, now):
                        result.woken.append(machine_id)
                    await session.commit()
        except Exception as exc:
            logger.error(
                "Box update wake failed for machine %s (%s)",
                machine_id,
                type(exc).__name__,
            )
    return result


async def _old_sweep(
    session: AsyncSession,
    machine: CloudMachine,
    workspaces: list[WorkspaceOnMachine],
    idle_minutes: int,
    retention_days: int,
    now: datetime,
    factory: async_sessionmaker[AsyncSession],
    onboarding_grace: timedelta = timedelta(0),
) -> None:
    store = CloudMachineStore()
    setting_up = onboarding(machine, workspaces, onboarding_grace, now)
    if admin_stopped(machine):
        return
    if machine.state == "queued" and now - machine.updated_at > QUEUED_TIMEOUT:
        machine.state = "error"
        machine.error_code = "machine_connect_timeout"
        machine.error = "The cloud machine was not scheduled within 10 minutes. Retry it in Switch Console, or contact your administrator if it still cannot start."
        machine.updated_at = now
        _report_failure(session, machine, "not_scheduled")
    elif _connect_timed_out(machine, now):
        machine.state = "error"
        machine.error_code = "machine_connect_timeout"
        machine.error = "The cloud machine started but did not connect to Switch within 10 minutes. Retry it in Switch Console, or ask your administrator to check the machine's startup logs."
        machine.updated_at = now
        _report_failure(
            session,
            machine,
            "never_connected",
            finer="wake_failed" if machine.heartbeat_at is not None else None,
        )
    elif _start_timed_out(machine, now):
        machine.state = "error"
        machine.error_code = "machine_connect_timeout"
        machine.error = "The cloud machine did not start within 10 minutes. Retry it in Switch Console, or contact your administrator if it still cannot start."
        machine.updated_at = now
        _report_failure(session, machine, "never_started")
    elif given_up(machine) and now - machine.updated_at > LATE_GRACE:
        machine.desired_state = "stopped"
        bump_revision(machine, now)
        record_machine_event(session, "stopped", "gave_up", machine.backend)
        logger.info(
            "Cloud machine %s: its box is stopped, its start given up (%s).",
            machine.id,
            machine.error_code,
        )
    elif _retention_lapsed(machine, now):
        machine.desired_state = "deleted"
        bump_revision(machine, now)
        await _revoke_box_controllers(factory, machine, workspaces)
    elif (
        _errored_unclaimed(machine, now, idle_minutes)
        and not ever_hosted(workspaces)
        and not setting_up
    ):
        await store.release_if_empty(
            machine, workspaces, retention_days=retention_days, now=now
        )
    elif idle_sleeping(machine) and not setting_up:
        await store.release_if_empty(
            machine, workspaces, retention_days=retention_days, now=now
        )
    elif (
        _idle_stops(machine, idle_minutes)
        and machine.state == "ready"
        and machine.desired_state == "running"
        and (
            controller_machine_idle(machine, timedelta(minutes=idle_minutes), now)
            or await owner_is_suspended(session, machine.owner_id)
        )
    ):
        if not setting_up and await store.release_if_empty(
            machine, workspaces, retention_days=retention_days, now=now
        ):
            record_machine_event(session, "stopped", "retained", machine.backend)
        else:
            store.stop(machine, "idle", now)
            with as_person(machine.owner_id, on_behalf=True):
                emit_after_commit(
                    session, current_telemetry(), "cloud_machine_idle_stopped", {}
                )
            record_machine_event(session, "stopped", "idle", machine.backend)


async def _old_lifecycles(
    session: AsyncSession,
    factory: async_sessionmaker[AsyncSession],
    candidates: list[CloudMachine],
    config: Any,
    now: datetime,
) -> None:
    store = CloudMachineStore()
    for candidate in candidates:
        if not _needs_sweep(candidate, now, config.hosted_idle_stop_minutes):
            continue
        machine = await store.locked(session, candidate.id)
        if machine is not None:
            await _old_sweep(
                session,
                machine,
                await workspaces_on(factory, machine.id),
                config.hosted_idle_stop_minutes,
                config.hosted_disk_retention_days,
                now,
                factory,
                timedelta(hours=config.hosted_onboarding_grace_hours),
            )
        await session.commit()


# ── A random world, built twice from the same seed ───────────────────────────


@dataclass
class World:
    """One copy of a seeded world: its machines in order, and each box's
    owner and workspace for the update sweep."""

    machine_ids: list[str] = field(default_factory=list)
    boxes: list[PendingBox] = field(default_factory=list)

    def index(self, machine_id: str) -> int:
        return self.machine_ids.index(machine_id)


def _spec(rng: random.Random, now: datetime, target_digest: str) -> list[dict]:
    """What each machine is, drawn from `rng`: only relative times and
    choices, so two worlds from the same seed are the same world."""
    ago = [
        timedelta(seconds=30),
        timedelta(minutes=2),
        timedelta(minutes=6),
        timedelta(minutes=12),
        timedelta(minutes=20),
        timedelta(minutes=45),
        timedelta(hours=2),
        timedelta(days=3),
    ]
    specs = []
    for _ in range(BOXES):
        backend = rng.choice(["box", "box", "box", "vm"])
        specs.append(
            {
                "backend": backend,
                "own_tenant": rng.choice(["zero", "zero", "other"]),
                "state": rng.choice(
                    [
                        "queued",
                        "provisioning",
                        "ready",
                        "ready",
                        "ready",
                        "ready",
                        "stopped",
                        "error",
                        "retained",
                    ]
                ),
                "desired_state": rng.choice(
                    ["running", "running", "running", "stopped", "retained"]
                ),
                "stop_reason": rng.choice(
                    [
                        None,
                        None,
                        None,
                        "idle",
                        "idle",
                        "owner",
                        "paused",
                        "admin",
                        "turned_off",
                        "suspended",
                        "migration",
                    ]
                ),
                "updated": rng.choice(ago),
                "running_observed": rng.choice([None, *ago[:6]]),
                "heartbeat": rng.choice([None, *ago[:4]]),
                "error_code": rng.choice(
                    [None, None, "box_not_made", *sorted(GIVEN_UP)]
                ),
                "retain_until": rng.choice(
                    [None, -timedelta(hours=1), timedelta(days=1)]
                ),
                "claimed": rng.choice([None, timedelta(minutes=10), timedelta(days=3)]),
                "active": rng.choice(ago),
                "image": rng.choice([OLD_DIGEST, OLD_DIGEST, target_digest, None]),
                "suspended": rng.random() < 0.2,
                # Its workspaces: its own (or tenant zero for a v1 machine)
                # most of the time, and another's row now and then.
                "own_row": rng.random() < 0.9,
                "stray_row": rng.random() < 0.25,
                "rows": [
                    {
                        "controller": rng.random() < 0.7,
                        "agents": rng.choice([0, 1, 1, 2]),
                        "report": rng.choice(
                            [
                                None,
                                {"at": rng.choice(ago[:4]), "sessions": 0},
                                {"at": rng.choice(ago[:4]), "sessions": 1},
                            ]
                        ),
                        "started": rng.choice([None, *ago[:5]]),
                        "turns": [
                            (
                                rng.choice(["running", "queued", "completed"]),
                                rng.choice(ago),
                            )
                            for _ in range(rng.choice([0, 0, 1, 2]))
                        ],
                    }
                    for _ in range(2)
                ],
                "record": rng.choice([None, None, "notified", "stopped"]),
            }
        )
    return specs


async def _build(
    factory: async_sessionmaker[AsyncSession],
    specs: list[dict],
    other: str,
    now: datetime,
    image: str,
) -> World:
    world = World()
    for spec in specs:
        async with factory() as session:
            owner = User(
                name="u",
                email=f"u-{uuid.uuid4().hex}@example.test",
                role="user",
                suspended_at=now - timedelta(hours=1) if spec["suspended"] else None,
                suspended_by_role="operator" if spec["suspended"] else None,
            )
            session.add(owner)
            await session.commit()
            owner_id = owner.id
        own = TENANT_ZERO_ID if spec["own_tenant"] == "zero" else other
        stray = other if own == TENANT_ZERO_ID else TENANT_ZERO_ID
        machine_id = str(uuid.uuid4())
        async with factory() as session:
            session.add(
                CloudMachine(
                    id=machine_id,
                    owner_id=owner_id,
                    tenant_id=own if spec["backend"] == "box" else None,
                    backend=spec["backend"],
                    state=spec["state"],
                    desired_state=spec["desired_state"],
                    stop_reason=spec["stop_reason"],
                    revision=1,
                    error_code=spec["error_code"],
                    retain_until=None
                    if spec["retain_until"] is None
                    else now + spec["retain_until"],
                    claimed_at=None
                    if spec["claimed"] is None
                    else now - spec["claimed"],
                    running_observed_at=None
                    if spec["running_observed"] is None
                    else now - spec["running_observed"],
                    heartbeat_at=None
                    if spec["heartbeat"] is None
                    else now - spec["heartbeat"],
                    active_at=now - spec["active"],
                    created_at=now - timedelta(days=4),
                    updated_at=now - spec["updated"],
                )
            )
            await session.commit()
        reports: dict[str, dict] = {}
        placed: list[tuple[str, str, list[tuple[str, timedelta]]]] = []
        for tenant_id, wanted, row in (
            (own, spec["own_row"], spec["rows"][0]),
            (stray, spec["stray_row"], spec["rows"][1]),
        ):
            if not wanted:
                continue
            async with tenant_session(factory, tenant_id) as session:
                machine = await session.get(CloudMachine, machine_id)
                assert machine is not None
                workspace = await add_workspace(
                    session,
                    machine,
                    created_at=now - timedelta(days=2 if tenant_id == own else 1),
                )
                if row["controller"]:
                    controller = await link_controller(session, machine)
                    for n in range(row["agents"]):
                        definition = await place_managed_agent(
                            session,
                            owner_id=owner_id,
                            controller_id=controller.id,
                            name=f"a{n}-{uuid.uuid4().hex[:10]}",
                        )
                        placed.append((tenant_id, definition.agent_id, row["turns"]))
                if row["report"] is not None:
                    report: dict[str, Any] = {
                        "at": (now - row["report"]["at"]).isoformat(),
                        "sessions_running": row["report"]["sessions"],
                    }
                    if row["started"] is not None:
                        report["started_at"] = (now - row["started"]).isoformat()
                    reports[workspace.id] = report
                await session.commit()
        for tenant_id, agent_id, turns in placed:
            async with tenant_session(factory, tenant_id) as session:
                for n, (status, at) in enumerate(turns):
                    session.add(
                        AgentSessionActivityItem(
                            tenant_id=tenant_id,
                            agent_id=agent_id,
                            session_id="s1",
                            turn_id=f"t{n}",
                            item_id="turn",
                            kind="turn",
                            revision=1,
                            status=status,
                            title="",
                            text="",
                            occurred_at=now - at,
                            updated_at=now - at,
                        )
                    )
                await session.commit()
        async with factory() as session:
            machine = await session.get(CloudMachine, machine_id)
            assert machine is not None
            heartbeat: dict[str, Any] = {}
            if reports:
                heartbeat["controllers"] = reports
            if spec["image"] is not None:
                heartbeat[BOX_KEY] = {"image": spec["image"]}
            machine.heartbeat = heartbeat or None
            await session.commit()
            if spec["record"] is not None:
                if spec["record"] == "notified":
                    await record_notified(
                        session,
                        machine_id,
                        image,
                        "high",
                        now,
                        now - timedelta(hours=1),
                    )
                else:
                    await record_stopped(
                        session, machine_id, image, "high", now - timedelta(hours=1)
                    )
                await session.commit()
        world.machine_ids.append(machine_id)
        world.boxes.append(PendingBox(machine_id, owner_id, own))
    return world


async def _rows(
    factory: async_sessionmaker[AsyncSession], world: World, now: datetime, image: str
) -> list[tuple]:
    """Every machine's state and update record, in world order, with times
    relative to `now` so two worlds compare."""
    out = []
    async with factory() as session:
        for machine_id in world.machine_ids:
            machine = await session.get(
                CloudMachine, machine_id, populate_existing=True
            )
            assert machine is not None
            record = await update_record(session, machine_id, image)

            def rel(at: datetime | None) -> timedelta | None:
                return None if at is None else at - now

            out.append(
                (
                    machine.state,
                    machine.desired_state,
                    machine.stop_reason,
                    machine.error_code,
                    machine.revision,
                    rel(machine.retain_until),
                    rel(machine.updated_at),
                    None
                    if record is None
                    else (
                        rel(record.notified_at),
                        rel(record.stopped_at),
                        rel(record.woken_at),
                    ),
                )
            )
    return out


@dataclass(frozen=True)
class Db:
    """One database two ways: `setup` as its owner, to build each world
    (rows in many workspaces at once), and `sweep` as the role Core runs as
    in production, which row-level security applies to, for every read and
    sweep under test, old and new alike."""

    setup: async_sessionmaker[AsyncSession]
    sweep: async_sessionmaker[AsyncSession]


@pytest_asyncio.fixture
async def db(rls_harness: RLSHarness) -> AsyncIterator[Db]:
    with tenant_scope(TENANT_ZERO_ID):
        yield Db(rls_harness.owner, rls_harness.restricted)


@pytest.fixture(autouse=True)
def nothing_failed(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """The sweeps log and carry on when a box fails, so a pass that failed
    for every box, old and new alike, would still compare equal: fail the
    test on any error logged instead (a read row-level security refused,
    say)."""
    caplog.set_level(logging.ERROR)
    yield
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == []


@pytest.fixture
async def other_tenant(db: Db) -> str:
    other = f"t-{uuid.uuid4().hex[:8]}"
    async with db.setup() as session:
        await add_tenant(session, other)
        await session.commit()
    return other


def _target(rng: random.Random, now: datetime, digest: str) -> UpdateTarget:
    severity = rng.choice(["critical", "high", "low"])
    published = rng.choice(
        [
            timedelta(0),
            timedelta(minutes=10),
            timedelta(hours=3, minutes=10),
            timedelta(hours=4, minutes=5),
            timedelta(hours=4, minutes=20),
            timedelta(hours=47, minutes=10),
            timedelta(days=3),
        ]
    )
    return UpdateTarget(
        f"registry.example/box@{digest}",
        severity,  # type: ignore[arg-type]
        now - published,
    )


# ── The reads, side by side ──────────────────────────────────────────────────


@pytest.mark.parametrize("seed", SEEDS)
async def test_the_batched_reads_answer_what_the_per_box_reads_did(
    db: Db, other_tenant: str, seed: int
) -> None:
    now = datetime.now(UTC)
    digest = "sha256:" + f"{seed:02d}" * 32
    rng = random.Random(seed)
    target = _target(rng, now, digest)
    world = await _build(
        db.setup, _spec(rng, now, digest), other_tenant, now, target.image
    )
    ids = world.machine_ids

    served = await workspaces_on_many(db.sweep, ids)
    assert served == {
        machine_id: await workspaces_on(db.sweep, machine_id) for machine_id in ids
    }

    assert await turn_activities(db.sweep, served, now) == {
        machine_id: await _old_turn_activity(db.sweep, machine_id, now)
        for machine_id in ids
    }

    async with db.sweep() as session:
        owners = [box.owner_id for box in world.boxes]
        assert await suspended_among(session, owners) == {
            owner for owner in owners if await owner_is_suspended(session, owner)
        }

    pending = StoredPendingUpdates(db.sweep, target)
    new, old = await pending.read(now), await _old_behind(pending, now)
    assert (new.target, new.held) == (old.target, old.held)
    assert sorted(new.boxes, key=lambda b: b.machine_id) == sorted(
        old.boxes, key=lambda b: b.machine_id
    )


# ── The sweeps, on two copies of one world ───────────────────────────────────


class _Notices:
    def __init__(self, world: World) -> None:
        self.world = world
        self.sent: list[tuple[int, str, datetime]] = []

    async def __call__(self, **notice: Any) -> None:
        (index,) = [
            i
            for i, b in enumerate(self.world.boxes)
            if b.owner_id == notice["owner_id"]
        ]
        self.sent.append((index, notice["severity"], notice["stop_at"]))


class _Fixed:
    """The boxes behind, named, with what each serves read on every pass as
    `StoredPendingUpdates` reads it, when `factory` is given."""

    def __init__(
        self,
        target: UpdateTarget,
        boxes: list[PendingBox],
        factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        self.target, self.boxes, self.factory = target, boxes, factory

    async def read(self, now: datetime) -> Pending:
        served = (
            {}
            if self.factory is None
            else await workspaces_on_many(
                self.factory, [box.machine_id for box in self.boxes]
            )
        )
        return Pending(self.target, self.boxes, False, served=served)

    async def still_pending(
        self, machine: CloudMachine, target: UpdateTarget, now: datetime
    ) -> bool:
        running = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get("image")
        return isinstance(running, str) and not target.runs(running)


def _by_index(world: World, result: SweepResult) -> tuple[list[int], ...]:
    return tuple(
        [world.index(machine_id) for machine_id in ids]
        for ids in (result.notified, result.stopped, result.waiting, result.woken)
    )


@pytest.mark.parametrize("seed", SEEDS)
async def test_the_box_update_sweep_decides_what_the_per_box_sweep_did(
    db: Db, other_tenant: str, seed: int
) -> None:
    now = datetime.now(UTC)
    # Each copy has a target image of its own, so the wakes it owes (read by
    # image across every box) are its own.
    old_digest_, new_digest = (
        "sha256:" + f"{seed:02d}" * 32,
        "sha256:" + f"{seed + 50:02d}" * 32,
    )
    rng = random.Random(seed)
    old_target = _target(rng, now, old_digest_)
    new_target = UpdateTarget(
        f"registry.example/box@{new_digest}",
        old_target.severity,
        old_target.published_at,
    )
    old_world = await _build(
        db.setup,
        _spec(random.Random(seed * 7), now, old_digest_),
        other_tenant,
        now,
        old_target.image,
    )
    new_world = await _build(
        db.setup,
        _spec(random.Random(seed * 7), now, new_digest),
        other_tenant,
        now,
        new_target.image,
    )
    # Only awake boxes on another image are behind (as `StoredPendingUpdates`
    # reads them), here named directly so each copy sweeps its own.
    old_pending = await _old_behind(StoredPendingUpdates(db.sweep, old_target), now)
    behind = {box.machine_id for box in old_pending.boxes}
    old_boxes = [b for b in old_world.boxes if b.machine_id in behind]
    new_boxes = [new_world.boxes[old_world.index(b.machine_id)] for b in old_boxes]

    async def old_turns(machine_id: str, at: datetime) -> TurnActivity:
        return await _old_turn_activity(db.sweep, machine_id, at)

    async def new_turns(
        served: Mapping[str, list[WorkspaceOnMachine]], at: datetime
    ) -> dict[str, TurnActivity]:
        return await turn_activities(db.sweep, served, at)

    old_notices, new_notices = _Notices(old_world), _Notices(new_world)
    # Two passes, the second a few minutes on, so a stop that waits on a turn
    # or a quiet spell, and a wake, get their turn too.
    for at in (now, now + timedelta(minutes=6)):
        old_result = await _old_sweep_box_updates(
            db.sweep, _Fixed(old_target, old_boxes), old_turns, old_notices, at
        )
        new_result = await sweep_box_updates(
            db.sweep,
            _Fixed(new_target, new_boxes, db.sweep),
            new_turns,
            new_notices,
            at,
        )
        assert _by_index(new_world, new_result) == _by_index(old_world, old_result)
    assert new_notices.sent == old_notices.sent
    assert await _rows(db.setup, new_world, now, new_target.image) == (
        await _rows(db.setup, old_world, now, old_target.image)
    )


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize(("idle_minutes", "grace_hours"), [(30, 0), (0, 0), (5, 24)])
async def test_the_lifecycle_sweep_decides_what_the_per_box_sweep_did(
    db: Db,
    other_tenant: str,
    seed: int,
    idle_minutes: int,
    grace_hours: int,
) -> None:
    now = datetime.now(UTC)
    config = SimpleNamespace(
        hosted_idle_stop_minutes=idle_minutes,
        hosted_disk_retention_days=7,
        hosted_onboarding_grace_hours=grace_hours,
    )
    image = "registry.example/box@sha256:" + "c" * 64
    worlds = [
        await _build(
            db.setup,
            _spec(random.Random(seed), now, digest_of(image)),
            other_tenant,
            now,
            image,
        )
        for _ in range(2)
    ]
    old_world, new_world = worlds

    async def candidates(session: AsyncSession, world: World) -> list[CloudMachine]:
        return list(
            await session.scalars(
                select(CloudMachine)
                .where(CloudMachine.id.in_(world.machine_ids))
                .order_by(CloudMachine.created_at)
            )
        )

    with no_tenant():
        async with db.sweep() as session:
            await _old_lifecycles(
                session,
                db.sweep,
                await candidates(session, old_world),
                config,
                now,
            )
            await session.commit()
        async with db.sweep() as session:
            await _sweep_lifecycles(
                session,
                db.sweep,
                await candidates(session, new_world),
                frozenset(),
                config,  # type: ignore[arg-type]
                now,
            )
            await session.commit()

    assert await _rows(db.setup, new_world, now, image) == (
        await _rows(db.setup, old_world, now, image)
    )

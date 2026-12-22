"""Updating one cloud device now, at its owner's press.

Settings › Devices shows each Switch Cloud box's version, the rollout's
target when the box is behind it, and an Update button for its owner
(`POST /gateway/hosted-machines/{id}/update`). Only the box's owner may
press it: decided here from the box's owner and the caller's session.

**When it's offered.** Whenever the operator's rollout has a target the box
isn't on, from publication, whatever the update's urgency, and never while
the rollout is paused or stopped: the operator says so in its claim report
(`canaries_passed`, its word that it takes a press now, a name from when
canary boxes had to prove the target first, and `blocked`), and only an
operator that can carry out the move (`update` capability) offers it at all.
No canary boxes are needed. An operator from before still says
`canaries_passed` only once its canaries have proven the target, and Update
waits for that with one of those. Never for a box that is paused,
suspended, stopped by an administrator, turned off or being moved.

**Two modes.** `when_idle` waits for the box's running turns to end, up to
`WAIT_FOR_IDLE`; past it the request is `still_busy` until the person
chooses `now` or to keep waiting another `WAIT_FOR_IDLE`. It is never forced
without a press: still busy `WAIT_AT_MOST` after the press, it ends
(`stayed_busy`). `now` stops running
turns straight away, each room told in a fixed line (`UPDATE_NOTICE_TEXT`).
The server decides from its own view: `now` from someone whose dialog showed
no agent busy (`seen_busy` false) while a turn is running is taken as
`when_idle` (`downgraded`), and such a request never stops a turn that
starts later either. A reply nobody was warned about is never cut off.

**A newer version meanwhile.** While a request waits, a newer target the
rollout has opened to presses moves the request to it, keeping its mode; one
an operator from before still holds on its canaries ends it
(`newer_testing`). Once the box is restarting
it finishes on the version it was pressed for (the operator is told which),
and the newer one is offered after as usual.

**How the box moves.** Core puts the box to sleep (an ordinary idle sleep),
and once it is seen asleep hands the operator an `update` action on the
claim channel pool and bind actions use. The operator moves the box's image
to its rollout's current target, only while asleep: Core names no image.
Core then wakes it and waits for it to start on the new image. A box already
asleep is moved without waking (`was_asleep`), and starts on the new image
next time. A message that would wake the box mid-move is held for at most
`WAKE_HOLD` (it stays stored, and is answered once the box is back).

**Failure.** A box that doesn't start on the new image within `START_WITHIN`
is put to sleep again and moved back to the image it ran (`phase` `back`,
an image the operator still allows), woken, and the request is `failed` with
a plain code; `rollback_failed` when it couldn't be moved back, so nothing
claims it runs its old version. A move the operator refuses, or that takes too long, leaves
the box on its old image and is `failed` too. Try again is a new press.

**Limits.** `DAILY_LIMIT` presses per box per rolling day (asking a
waiting request to go now, or to keep waiting, is the same press),
`IN_FLIGHT_LIMIT` boxes restarting at once across the server, and
`PRESSES_PER_MINUTE` calls a minute per person. Every press is audited
(`hosted.box_update_now`): who, the box's keyed id, the mode and what came
of it; and each update's outcome.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from sqlalchemy import ColumnElement, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from switch_core.db.audit import (
    AuditAction,
    ServerAuditAction,
    record_audit_event,
    record_server_audit_event,
)
from switch_core.db.models import (
    AgentDefinition,
    AgentSessionActivityItem,
    ApprovalRequest,
    BoxUpdateRequest,
    CloudMachine,
    HostedMigration,
    MachineWorkspace,
    ServerAuditEvent,
    require_tenant_id,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.box_update_request_store import WAKE_HOLD
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineConflict,
    CloudMachineStore,
    _advisory_lock,
    managed_agent_ids,
    workspace_on,
    workspaces_on,
)
from switch_core.db.stores.hosted_pool_store import operator
from switch_core.db.stores.session_activity_store import TURN_ITEM_ID
from switch_core.delivery.restart_notice import UPDATE_NOTICE_TEXT, restart_notice_key
from switch_core.observability.hosted import (
    record_machine_event,
    record_update_now,
    record_update_now_seconds,
)
from switch_core.tenant_context import no_tenant, tenant_scope
from switch_core.visibility.alerts import Condition, Verdict, apply_alert
from switch_core.visibility.box_facts import BOX_KEY
from switch_core.visibility.box_identity import box_keyed_id
from switch_core.visibility.box_provision import ProvisionRefused, current_box_namespace
from switch_core.visibility.box_updates import (
    OPERATOR_FRESH,
    TURN_STALE,
)

if TYPE_CHECKING:
    from switch_core.visibility.keyed_id import KeyedIdKey

logger = logging.getLogger(__name__)

Mode = Literal["when_idle", "now"]
State = Literal[
    "waiting",
    "still_busy",
    "restarting",
    "starting",
    "ready_on_wake",
    "done",
    "failed",
]

#: How long `when_idle` waits for running turns before asking the person.
WAIT_FOR_IDLE = timedelta(minutes=30)
#: How long after the press a request that hasn't started restarting ends,
#: whatever holds it up (turns still running, or the operator not heard from).
WAIT_AT_MOST = timedelta(hours=2)
#: How long a box moved while asleep is held open to be checked on its next
#: wake (`ready_on_wake`): past it, closed quietly as done (no alert, no
#: email), leaving that wake to the automatic rollout's own watch.
READY_ON_WAKE_FOR = timedelta(days=30)
#: How long the rollout may be reported closed to presses, for no explicit
#: reason, before a waiting request ends: one report (a pass cut short) never
#: ends it. A pause or stop ends it at once.
CLOSED_FOR = timedelta(minutes=10)
#: How recent the operator's report must be for Core to put a box to sleep
#: for it: one that has gone quiet would leave the box asleep, unmoved.
OPERATOR_HEARD_WITHIN = timedelta(seconds=60)
#: How long the box may take to be seen asleep once Core asked, and how long
#: the operator may take to move it once the action is written. A message that
#: wakes the box meanwhile is held for at most `WAKE_HOLD` (2 minutes) and then
#: goes through, ending the update: a person's message is never delayed longer
#: for an update. With no message waiting, the move may take up to these.
STOP_WITHIN = timedelta(minutes=5)
MOVE_WITHIN = timedelta(minutes=5)
#: How long a woken box may take to start on the new image before it's
#: moved back.
START_WITHIN = timedelta(minutes=10)
#: How long the operator holds a claimed action before it may be handed out
#: again (its steps are safe to repeat).
LEASE = timedelta(seconds=120)
DAILY_LIMIT = 5
IN_FLIGHT_LIMIT = 20
PRESSES_PER_MINUTE = 10
#: How long a finished request is still shown with the device.
DONE_SHOWN_FOR = timedelta(minutes=15)
FAILED_SHOWN_FOR = timedelta(hours=24)

#: `ready_on_wake`: moved while asleep, and checked to start on its new
#: version when it next wakes, as an awake box is.
ACTIVE: tuple[State, ...] = (
    "waiting",
    "still_busy",
    "restarting",
    "starting",
    "ready_on_wake",
)
IN_FLIGHT: tuple[State, ...] = ("restarting", "starting")
#: Why an update failed, as the device list says it: fixed words only.
#: `not_available` the rollout closed or moved on before it started,
#: `stopped` the box was paused, suspended, stopped by an administrator,
#: turned off or moved meanwhile, `update_failed` it couldn't be moved (it
#: runs its old version), `start_failed` it didn't start on the new version
#: and was moved back, `rollback_failed` it didn't start on the new version
#: and couldn't be moved back, `stayed_busy` its agents were still replying
#: `WAIT_AT_MOST` after the press, `newer_testing` a newer version came out
#: while it waited and an operator from before still holds it on its
#: canaries, `move_unconfirmed` an asleep
#: box the operator never answered for: it wakes on whichever allowed image
#: it was left on.
ERRORS = frozenset(
    {
        "not_available",
        "stopped",
        "update_failed",
        "start_failed",
        "rollback_failed",
        "stayed_busy",
        "newer_testing",
        "move_unconfirmed",
    }
)
#: What the operator may name as the step an `update` action failed at.
ACTION_FAILED_AT = frozenset(
    {
        "update_not_mapped",
        "update_rollout_closed",
        "update_box_awake",
        "update_box_changed",
        "update_image_not_allowed",
        "object_refused",
    }
)
#: The stops nothing here ever acts on a box under.
HELD_STOPS = frozenset({"paused", "turned_off", "admin", "migration", "suspended"})
#: What the operator says closes the rollout to a press.
ROLLOUT_CLOSED = frozenset({"paused", "stopped_box_not_ready", "waiting_on_canaries"})
#: What the operator says puts the rollout on hold, as a person reads it.
ROLLOUT_HELD = frozenset({"paused", "stopped_box_not_ready"})
#: A move that has ended, either way.
MIGRATION_ENDED = ("done", "rolled_back", "cleaned")

NOT_FOUND = "Cloud machine not found."
NOT_AVAILABLE = "There's no update for this cloud device right now."
DAILY_LIMIT_REACHED = (
    f"You've updated this cloud device {DAILY_LIMIT} times today. Try again tomorrow."
)
TARGET_CHANGED = "There's a newer version for this cloud device. Have a look first."
TOO_MANY = "Too many update requests. Try again in a minute."
BUSY = "Lots of updates are running. Try again in a few minutes."


# ── The rollout, as the operator last reported it ───────────────────────────


@dataclass(frozen=True)
class Rollout:
    """The operator's target (`sha256:` and its first 12 hex characters),
    None when it hasn't reported one lately; whether a press is taken now;
    the release names it gave its images, by full digest; whether it is on
    hold (paused, or stopped on a box that didn't come ready); and whether
    an operator from before still holds its target on its canaries."""

    target: str | None
    open: bool
    names: Mapping[str, str]
    on_hold: bool
    testing: bool
    #: When the operator last reported; None when it hasn't lately.
    seen_at: datetime | None


async def read_rollout(session: AsyncSession, now: datetime) -> Rollout:
    report = await operator(session)
    if report is None or now - report.seen_at > OPERATOR_FRESH:
        return Rollout(None, False, {}, False, False, None)
    rollout = report.rollout or {}
    short = rollout.get("image")
    if not isinstance(short, str):
        return Rollout(None, False, {}, False, False, None)
    names = rollout.get("image_names")
    blocked = set(rollout.get("blocked") or [])
    on_hold = bool(blocked & ROLLOUT_HELD)
    # The operator's word that it takes a press now. Canary boxes are no longer
    # needed: `canaries_configured` is no longer read. An operator from before
    # says it only once its canaries have proven the target, and doesn't say
    # at all if older still (then Update is never offered).
    passed = rollout.get("canaries_passed") is True
    # Still on its canaries: only an operator from before has that stage.
    testing = rollout.get("stage") == "canary" or "waiting_on_canaries" in blocked
    is_open = (
        "update" in (report.capabilities or [])
        and passed
        and not blocked & ROLLOUT_CLOSED
    )
    return Rollout(
        f"sha256:{short}",
        is_open,
        {
            digest: name
            for digest, name in (names.items() if isinstance(names, dict) else [])
            if isinstance(digest, str) and isinstance(name, str)
        },
        on_hold,
        testing and not on_hold and not is_open,
        report.seen_at,
    )


async def release_names(session: AsyncSession) -> Mapping[str, str]:
    """The release names the operator last gave its images, however long
    ago: names don't go stale as the rollout does."""
    report = await operator(session)
    names = ((report.rollout or {}) if report is not None else {}).get("image_names")
    return {
        digest: name
        for digest, name in (names.items() if isinstance(names, dict) else [])
        if isinstance(digest, str) and isinstance(name, str)
    }


# The shortest digest prefix a release is matched by: the operator's short
# form.
MIN_DIGEST_HEX = 12


def _bare_digest(image: str) -> str:
    """The hex of an image's digest, however it's written: a full ref
    (`registry/repo@sha256:…`, from any registry), `sha256:…`, or the hex,
    whole or short."""
    return image.rpartition("@")[2].removeprefix("sha256:")


def named_release(names: Mapping[str, str], digest: str) -> str | None:
    """A digest's release name, as the operator named it; None for one it
    gave no name (never shown as a digest: the apps say how it stands).
    Either side may be a full ref, `sha256:` and hex, or the hex (whole or
    short): they're compared by the hex alone."""
    wanted = _bare_digest(digest)
    if not wanted:
        return None
    found: set[str] = set()
    for full, name in names.items():
        known = _bare_digest(full)
        if known == wanted:
            return name
        # A prefix only from the operator's 12-hex short form up: anything
        # shorter could match two releases.
        if min(len(known), len(wanted)) >= MIN_DIGEST_HEX and (
            known.startswith(wanted) or wanted.startswith(known)
        ):
            found.add(name)
    # Two releases matching the same prefix: none is named, never a guess.
    return found.pop() if len(found) == 1 else None


def running_image(machine: CloudMachine) -> str | None:
    """The digest the box scaler last reported the box on."""
    image = ((machine.heartbeat or {}).get(BOX_KEY) or {}).get("image")
    return image if isinstance(image, str) else None


def _runs(machine: CloudMachine, target: str) -> bool:
    image = running_image(machine)
    return image is not None and image.startswith(target)


async def _moved_by_the_rollout(
    session: AsyncSession,
    machine: CloudMachine,
    request: BoxUpdateRequest,
    now: datetime,
) -> bool:
    """Whether a box pressed forward already runs the version pressed for, or
    the rollout's newer target: the automatic rollout moved it meanwhile."""
    if _runs(machine, request.target_image):
        return True
    newer = (await read_rollout(session, now)).target
    return newer is not None and _runs(machine, newer)


async def _migrating(session: AsyncSession, machine_id: str) -> bool:
    found = await session.scalar(
        select(func.count())
        .select_from(HostedMigration)
        .where(
            HostedMigration.machine_id == machine_id,
            HostedMigration.step.not_in(MIGRATION_ENDED),
        )
    )
    return bool(found)


async def held(session: AsyncSession, machine: CloudMachine) -> bool:
    """Whether the box is one nothing here acts on: paused, suspended,
    stopped by an administrator, turned off, being moved, or gone."""
    return _held_by(machine, await _migrating(session, machine.id))


def _asleep(machine: CloudMachine) -> bool:
    """Asleep, and woken only by a message or its owner."""
    return machine.desired_state == "stopped" and machine.stop_reason in (
        "idle",
        "owner",
    )


# ── Turns on the box ────────────────────────────────────────────────────────


def live_turn(now: datetime) -> ColumnElement[bool]:
    """Whether a turn row (still `queued` or `running`) is a reply going on,
    as the orphan sweep judges one (`SessionActivityStore.end_orphaned_turns`):
    anything in the turn, its own row or any step, moved within `TURN_STALE`
    (a long reply's turn row may sit unchanged while its tools run), or it
    waits on an open request a person hasn't answered. Otherwise it is a dead
    host's, and neither busy nor stopped."""
    turn = AgentSessionActivityItem
    step = aliased(AgentSessionActivityItem)
    moved = exists().where(
        step.tenant_id == turn.tenant_id,
        step.agent_id == turn.agent_id,
        step.session_id == turn.session_id,
        step.turn_id == turn.turn_id,
        step.updated_at > now - TURN_STALE,
    )
    waiting = exists().where(
        ApprovalRequest.tenant_id == turn.tenant_id,
        ApprovalRequest.agent_id == turn.agent_id,
        ApprovalRequest.session_id == turn.session_id,
        ApprovalRequest.turn_id == turn.turn_id,
        ApprovalRequest.state == "open",
    )
    return or_(moved, waiting)


async def busy_agent_ids(
    session: AsyncSession, controller_id: str | None, now: datetime
) -> list[str]:
    """The bound workspace's agents on `controller_id` with a turn running
    now (left running for `TURN_STALE` is a dead host's, not running)."""
    agents = await managed_agent_ids(session, controller_id)
    if not agents:
        return []
    rows = await session.scalars(
        select(AgentSessionActivityItem.agent_id)
        .where(
            AgentSessionActivityItem.agent_id.in_(agents),
            AgentSessionActivityItem.kind == "turn",
            AgentSessionActivityItem.status.in_(("queued", "running")),
            live_turn(now),
        )
        .distinct()
    )
    return sorted(rows.all())


async def busy_agents_on(
    session_factory: async_sessionmaker[AsyncSession], machine_id: str, now: datetime
) -> int:
    """How many agents have a turn running on the box now, in every workspace
    it serves (each on a session of its own with that workspace bound). A
    turn left running for `TURN_STALE` is a dead host's, not running.

    A box serves only its own workspace (`hosted_machine_store.workspace_on`,
    `workspaces_on`): another workspace's row left on it counts for nothing.
    So this, `_turns_now` and `_mark_interrupted` (which read the box's own
    workspace in the step's transaction) always see the same turns; a test
    pins it with a second workspace's row on the box."""
    count = 0
    for workspace in await workspaces_on(session_factory, machine_id):
        with tenant_scope(workspace.tenant_id):
            async with session_factory() as session:
                count += len(
                    await busy_agent_ids(session, workspace.controller_id, now)
                )
                await session.commit()
    return count


# ── What the device list shows ──────────────────────────────────────────────


async def _latest_request(
    session: AsyncSession, machine_id: str
) -> BoxUpdateRequest | None:
    found: BoxUpdateRequest | None = await session.scalar(
        select(BoxUpdateRequest)
        .where(BoxUpdateRequest.machine_id == machine_id)
        .order_by(BoxUpdateRequest.started_at.desc())
        .limit(1)
    )
    return found


async def active_request(
    session: AsyncSession, machine_id: str
) -> BoxUpdateRequest | None:
    found: BoxUpdateRequest | None = await session.scalar(
        select(BoxUpdateRequest)
        .where(
            BoxUpdateRequest.machine_id == machine_id,
            BoxUpdateRequest.state.in_(ACTIVE),
        )
        .execution_options(populate_existing=True)
    )
    return found


def _shown_request(
    machine: CloudMachine, latest: BoxUpdateRequest | None, now: datetime
) -> BoxUpdateRequest | None:
    """Of the box's latest request, the one the device list shows: one under
    way; one done lately, or done on an asleep box that hasn't woken on its
    new version yet; one failed lately while the box is still where it
    was."""
    if latest is None or latest.state in ACTIVE:
        return latest
    finished = latest.finished_at or latest.updated_at
    if latest.state == "done":
        return latest if now - finished <= DONE_SHOWN_FOR else None
    # Shown for a day, unless the box has since come up fine on the target (the
    # rollout moved it); one left broken there (`rollback_failed`) stays shown.
    if now - finished > FAILED_SHOWN_FOR or (
        _runs(machine, latest.target_image) and machine.state == "ready"
    ):
        return None
    return latest


def held_back(latest: BoxUpdateRequest | None, rollout: Rollout) -> bool:
    """Whether the box's last update didn't start on the rollout's current
    target and was moved back (`start_failed`): that version isn't offered
    again (pressing would fail the same way) until a new target comes out.
    The operator holds the box off it too (`Rollout.press_held`)."""
    return (
        latest is not None
        and latest.state == "failed"
        and latest.error == "start_failed"
        and rollout.target is not None
        and latest.target_image == rollout.target
    )


def rolled_back_from(machine: CloudMachine, rollout: Rollout) -> bool:
    """Whether the rollout moved the box back from its current target (it
    never came ready there, `box_rollback`): not offered again until a new
    target comes out, as for a press that was moved back."""
    return (
        rollout.target is not None
        and machine.rolled_back_target is not None
        and rollout.target.startswith(f"sha256:{machine.rolled_back_target}")
    )


def held_back_text(names: Mapping[str, str], current: str | None) -> str:
    on = (None if current is None else named_release(names, current)) or (
        "its current version"
    )
    return (
        f"This version didn't start on your cloud device, so it's staying on {on}. "
        "It will update once a fixed version is out."
    )


def _ready_on_wake(machine: CloudMachine, request: BoxUpdateRequest) -> bool:
    """Moved while asleep and not woken since: it starts on its new version
    next time."""
    return request.state == "ready_on_wake"


def request_view(request: BoxUpdateRequest, names: Mapping[str, str]) -> dict[str, Any]:
    """The update as the device list shows it, `target` the release it moves
    the box to (None where the operator gave it no name): the device's own
    `target` goes once the box runs it, mid-start."""
    waits = request.state in ("waiting", "still_busy")
    return {
        "target": named_release(names, request.target_image),
        "mode": request.mode,
        "state": request.state,
        "started_at": request.started_at.isoformat(),
        "wait_until": request.wait_until.isoformat()
        if waits and request.wait_until is not None
        else None,
        "error": request.error,
        "downgraded": request.downgraded and waits,
        # Waiting on a reply that started after the person chose to stop
        # replies: never cut, as nobody was warned of it; pressing Update now
        # again from the busy dialog covers it.
        "late_reply": request.downgraded and request.may_interrupt and waits,
        "was_asleep": request.was_asleep,
    }


@dataclass(frozen=True)
class _BoxFacts:
    """What the device list reads of a box besides itself: its latest update
    request, whether it is being moved, and how many of its agents are busy."""

    latest: BoxUpdateRequest | None
    migrating: bool
    busy: int


async def _box_facts(
    session: AsyncSession,
    boxes: Mapping[str, tuple[CloudMachine, MachineWorkspace]],
    now: datetime,
) -> dict[str, _BoxFacts]:
    """`_BoxFacts` for each of `boxes` (by any key), `session` bound to their
    workspace, in the same few statements however many there are."""
    if not boxes:
        return {}
    machine_ids = [machine.id for machine, _ in boxes.values()]
    latest = {
        request.machine_id: request
        for request in await session.scalars(
            select(BoxUpdateRequest)
            .where(BoxUpdateRequest.machine_id.in_(machine_ids))
            .order_by(BoxUpdateRequest.machine_id, BoxUpdateRequest.started_at.desc())
            .distinct(BoxUpdateRequest.machine_id)
            .execution_options(populate_existing=True)
        )
    }
    migrating = set(
        await session.scalars(
            select(HostedMigration.machine_id)
            .where(
                HostedMigration.machine_id.in_(machine_ids),
                HostedMigration.step.not_in(MIGRATION_ENDED),
            )
            .distinct()
        )
    )
    controllers = [
        workspace.controller_id
        for _, workspace in boxes.values()
        if workspace.controller_id is not None
    ]
    busy: dict[str, int] = {}
    if controllers:
        rows = await session.execute(
            select(
                AgentDefinition.controller_id,
                func.count(func.distinct(AgentSessionActivityItem.agent_id)),
            )
            .join(
                AgentSessionActivityItem,
                AgentSessionActivityItem.agent_id == AgentDefinition.agent_id,
            )
            .where(
                AgentDefinition.tenant_id == require_tenant_id(),
                AgentDefinition.controller_id.in_(controllers),
                AgentSessionActivityItem.kind == "turn",
                AgentSessionActivityItem.status.in_(("queued", "running")),
                live_turn(now),
            )
            .group_by(AgentDefinition.controller_id)
        )
        busy = {controller: count for controller, count in rows.tuples() if controller}
    return {
        key: _BoxFacts(
            latest.get(machine.id),
            machine.id in migrating,
            busy.get(workspace.controller_id or "", 0),
        )
        for key, (machine, workspace) in boxes.items()
    }


def _held_by(machine: CloudMachine, migrating: bool) -> bool:
    return (
        machine.state == "deleted"
        or machine.desired_state in ("retained", "deleted")
        or machine.stop_reason in HELD_STOPS
        or migrating
    )


def _version(
    machine: CloudMachine,
    rollout: Rollout,
    facts: _BoxFacts,
    viewer_id: str,
    now: datetime,
) -> dict[str, Any]:
    """The version as `viewer_id` sees it: to anyone but the owner, only the
    version fields, never how busy its agents are or an update under way."""
    shown = _owner_version(machine, rollout, facts, viewer_id, now)
    if viewer_id != machine.owner_id:
        shown = {**shown, "can_update": False, "busy_agents": 0, "update": None}
    return shown


def _owner_version(
    machine: CloudMachine,
    rollout: Rollout,
    facts: _BoxFacts,
    viewer_id: str,
    now: datetime,
) -> dict[str, Any]:
    current = running_image(machine)
    behind = (
        rollout.target is not None
        and current is not None
        and not current.startswith(rollout.target)
    )
    request = _shown_request(machine, facts.latest, now)
    if request is not None and _ready_on_wake(machine, request):
        # Moved already: what it wakes on, and nothing more to press.
        return {
            "current": None
            if current is None
            else named_release(rollout.names, current),
            "target": named_release(rollout.names, request.target_image),
            "held_back": False,
            "up_to_date": False,
            "on_hold": False,
            "update_available": False,
            "can_update": False,
            "busy_agents": 0,
            "update": request_view(request, rollout.names),
        }
    held = held_back(facts.latest, rollout) or rolled_back_from(machine, rollout)
    available = behind and rollout.open and not held
    return {
        "held_back": held,
        "current": None if current is None else named_release(rollout.names, current),
        "target": named_release(rollout.names, rollout.target)
        if behind and rollout.target is not None
        else None,
        "up_to_date": rollout.target is not None
        and current is not None
        and current.startswith(rollout.target),
        "on_hold": behind and rollout.on_hold,
        "update_available": available,
        "can_update": available
        and viewer_id == machine.owner_id
        and not _held_by(machine, facts.migrating),
        "busy_agents": facts.busy,
        "update": None if request is None else request_view(request, rollout.names),
    }


async def version_view(
    session: AsyncSession,
    machine: CloudMachine,
    workspace: MachineWorkspace,
    viewer_id: str,
    now: datetime,
) -> dict[str, Any]:
    """The box's version as Settings › Devices shows it, `session` bound to
    the box's workspace: what it runs and the rollout's target while it is
    behind, by release name; whether it is up to date or the rollout on
    hold; whether an update is offered and whether the viewer may press it
    (only its owner); how many of its agents are busy; and the update under
    way, or lately finished. `current` is None for a digest the operator
    gave no release name: the apps then say "Latest" or "Update available"."""
    rollout = await read_rollout(session, now)
    facts = await _box_facts(session, {machine.id: (machine, workspace)}, now)
    return _version(machine, rollout, facts[machine.id], viewer_id, now)


async def version_views(
    session: AsyncSession,
    boxes: Mapping[str, tuple[CloudMachine, MachineWorkspace]],
    viewer_id: str,
    now: datetime,
) -> dict[str, dict[str, Any]]:
    """`version_view` for each of `boxes`, by the same keys, in the same few
    statements however many there are."""
    if not boxes:
        return {}
    rollout = await read_rollout(session, now)
    facts = await _box_facts(session, boxes, now)
    return {
        key: _version(machine, rollout, facts[key], viewer_id, now)
        for key, (machine, _) in boxes.items()
    }


# ── A press ──────────────────────────────────────────────────────────────────


class PressRefused(Exception):
    """A press Core won't take: its status, a fixed `code` and a plain
    `detail`."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Pressed:
    request: BoxUpdateRequest
    downgraded: bool


async def _audit_press(
    session: AsyncSession,
    key: KeyedIdKey | None,
    machine: CloudMachine,
    user_id: str,
    mode: Mode,
    outcome: str,
) -> None:
    await record_server_audit_event(
        session,
        actor_user_id=user_id,
        action=ServerAuditAction.HOSTED_BOX_UPDATE_NOW,
        target_type="box",
        target_id=None if key is None else box_keyed_id(key, machine),
        details={"phase": "pressed", "mode": mode, "outcome": outcome},
    )


async def _refuse(
    session: AsyncSession,
    key: KeyedIdKey | None,
    machine: CloudMachine,
    user_id: str,
    mode: Mode,
    refused: PressRefused,
) -> PressRefused:
    """The refusal, audited (the caller commits) and counted."""
    await _audit_press(session, key, machine, user_id, mode, refused.code)
    record_update_now(refused.code, "none")
    return refused


async def too_many_presses(session: AsyncSession, user_id: str, now: datetime) -> bool:
    """Whether `user_id` has pressed Update `PRESSES_PER_MINUTE` times in the
    last minute, refusals included: checked before anything else."""
    return await presses_last_minute(session, user_id, now) >= PRESSES_PER_MINUTE


async def presses_last_minute(
    session: AsyncSession, user_id: str, now: datetime
) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(ServerAuditEvent)
            .where(
                ServerAuditEvent.action
                == ServerAuditAction.HOSTED_BOX_UPDATE_NOW.value,
                ServerAuditEvent.actor_user_id == user_id,
                ServerAuditEvent.details["phase"].astext == "pressed",
                ServerAuditEvent.occurred_at > now - timedelta(minutes=1),
            )
        )
        or 0
    )


async def _in_flight(session: AsyncSession, besides: str | None = None) -> int:
    query = (
        select(func.count())
        .select_from(BoxUpdateRequest)
        .where(BoxUpdateRequest.state.in_(IN_FLIGHT))
    )
    if besides is not None:
        query = query.where(BoxUpdateRequest.id != besides)
    return int(await session.scalar(query) or 0)


def _change(
    request: BoxUpdateRequest,
    mode: Mode,
    seen_busy: bool,
    keep_waiting: bool,
    busy: bool,
    now: datetime,
) -> bool:
    """A press on a request already under way: the same request, asked to go
    now or to keep waiting, or asked again (a second tab, a double click, a
    press while it restarts: the request as it is). Whether it was
    downgraded."""
    if request.state in IN_FLIGHT or request.state == "ready_on_wake":
        return False  # under way, or moved already: the request as it is
    if mode == "now":
        if busy and not seen_busy:
            # Not warned that agents are busy: it keeps waiting.
            downgraded = request.mode != "now" or not request.may_interrupt
            request.downgraded = request.downgraded or downgraded
            return downgraded
        request.downgraded = False
        request.mode = "now"
        if seen_busy and busy:
            # Warned, with replies running now: those may be stopped, the
            # ones that started since an earlier press included.
            request.may_interrupt = True
            request.forced_at = now
        request.state = "waiting"
        request.updated_at = now
        return False
    if request.mode == "now":
        return False  # asked to go now already: it stays so
    if keep_waiting and request.state == "still_busy":
        request.state = "waiting"
        request.wait_until = now + WAIT_FOR_IDLE
        request.updated_at = now
    return False


async def press(
    session: AsyncSession,
    machine: CloudMachine,
    workspace: MachineWorkspace,
    user_id: str,
    mode: Mode,
    seen_busy: bool,
    keep_waiting: bool,
    seen_target: str | None,
    busy: bool,
    key: KeyedIdKey | None,
    now: datetime,
) -> Pressed:
    """A press of Update on `machine` by `user_id`, with the machine locked
    and `session` bound to its workspace: a new request, or the one under way
    changed. `seen_target` is the release the person's page offered, where
    the app says: another target now is refused (`target_changed`) so the
    page can show it first. Raises `PressRefused`, audited, for one Core
    won't take. `busy` is whether an agent on the box has a turn running now
    (`busy_agents_on`, every workspace it serves). The caller commits either
    way."""
    if machine.owner_id != user_id:
        # As the lifecycle route answers someone else's machine: as if it
        # weren't there, and nothing recorded of a move nobody may make.
        record_update_now("not_owner", "none")
        raise PressRefused(404, "not_found", NOT_FOUND)
    active = await active_request(session, machine.id)
    if active is not None:
        try:
            downgraded = _change(active, mode, seen_busy, keep_waiting, busy, now)
        except PressRefused as refused:
            raise await _refuse(session, key, machine, user_id, mode, refused) from None
        await _audit_press(
            session,
            key,
            machine,
            user_id,
            mode,
            "downgraded" if downgraded else "changed",
        )
        record_update_now("downgraded" if downgraded else "changed", "none")
        await session.flush()
        return Pressed(active, downgraded)
    rollout = await read_rollout(session, now)
    current = running_image(machine)
    if (
        machine.backend != "box"
        or rollout.target is None
        or not rollout.open
        or current is None
        or current.startswith(rollout.target)
        or await held(session, machine)
    ):
        raise await _refuse(
            session,
            key,
            machine,
            user_id,
            mode,
            PressRefused(409, "not_available", NOT_AVAILABLE),
        )
    latest = await _latest_request(session, machine.id)
    if held_back(latest, rollout) or rolled_back_from(machine, rollout):
        raise await _refuse(
            session,
            key,
            machine,
            user_id,
            mode,
            PressRefused(409, "held_back", held_back_text(rollout.names, current)),
        )
    if seen_target is not None and seen_target != named_release(
        rollout.names, rollout.target
    ):
        raise await _refuse(
            session,
            key,
            machine,
            user_id,
            mode,
            PressRefused(409, "target_changed", TARGET_CHANGED),
        )
    today = await session.scalar(
        select(func.count())
        .select_from(BoxUpdateRequest)
        .where(
            BoxUpdateRequest.machine_id == machine.id,
            BoxUpdateRequest.started_at > now - timedelta(days=1),
        )
    )
    if (today or 0) >= DAILY_LIMIT:
        raise await _refuse(
            session,
            key,
            machine,
            user_id,
            mode,
            PressRefused(429, "daily_limit", DAILY_LIMIT_REACHED),
        )
    await _advisory_lock(session, "box-update-now-in-flight")
    if await _in_flight(session) >= IN_FLIGHT_LIMIT:
        raise await _refuse(
            session, key, machine, user_id, mode, PressRefused(429, "busy", BUSY)
        )
    downgraded = mode == "now" and busy and not seen_busy
    # Replies may be stopped only by someone shown them busy, while they are:
    # a forged or stale `seen_busy` with nothing running stops nothing.
    forced = mode == "now" and seen_busy and busy
    request = BoxUpdateRequest(
        id=str(uuid4()),
        machine_id=machine.id,
        requested_by=user_id,
        mode="when_idle" if downgraded else mode,
        may_interrupt=forced,
        forced_at=now if forced else None,
        downgraded=downgraded,
        state="waiting",
        phase="forward",
        target_image=rollout.target,
        previous_image=current,
        was_asleep=False,
        started_at=now,
        wait_until=now + WAIT_FOR_IDLE,
        updated_at=now,
    )
    session.add(request)
    await _audit_press(
        session, key, machine, user_id, mode, "downgraded" if downgraded else "accepted"
    )
    record_update_now("downgraded" if downgraded else "accepted", "none")
    await session.flush()
    return Pressed(request, downgraded)


# ── The sweep ────────────────────────────────────────────────────────────────

#: Posting a line in a room as an agent (`MessageRouter.post_as_agent`).
PostAsAgent = Callable[..., Awaitable[str | None]]
#: Emailing an owner that their update didn't finish
#: (`box_update_notice.notify_update_now_ended`, the session factory and
#: mailer bound): owner, workspace, error, whether it was asleep, the
#: release it runs.
NotifyEnded = Callable[..., Awaitable[None]]


@dataclass(frozen=True)
class _Ending:
    owner_id: str
    tenant_id: str
    error: str | None
    was_asleep: bool
    version: str | None


def _finish(
    session: AsyncSession,
    request: BoxUpdateRequest,
    state: Literal["done", "failed"],
    now: datetime,
    error: str | None = None,
) -> None:
    if error is not None and error not in ERRORS:
        raise ValueError(f"not an update error: {error}")
    request.state = state
    request.error = error
    request.finished_at = now
    request.updated_at = now
    record_update_now(state, error or "none")
    if state == "done":
        record_update_now_seconds((now - request.started_at).total_seconds())


def _wake(
    store: CloudMachineStore,
    session: AsyncSession,
    machine: CloudMachine,
    now: datetime,
) -> None:
    """Wake the box put to sleep for the update; never one another stop holds."""
    if machine.desired_state != "stopped" or machine.stop_reason != "idle":
        return
    try:
        store.start(machine, now)
    except CloudMachineConflict:
        return
    record_machine_event(session, "woken", "update", machine.backend)


def _sleep(
    store: CloudMachineStore,
    session: AsyncSession,
    machine: CloudMachine,
    now: datetime,
) -> None:
    if machine.desired_state == "running":
        store.stop(machine, "idle", now)
        record_machine_event(session, "stopped", "update", machine.backend)


def _to_restarting(
    request: BoxUpdateRequest, phase: Literal["forward", "back"], now: datetime
) -> None:
    request.state = "restarting"
    request.phase = phase
    request.stopping_at = now
    request.wake_held_at = None
    request.action_id = None
    request.action_claim = None
    request.action_lease_until = None
    request.action_at = None
    request.action_result = None
    request.action_failed_at = None
    request.updated_at = now


def _failed_move(request: BoxUpdateRequest) -> str:
    """A move that didn't happen: forward, the box runs its old version; back,
    it is on neither for sure."""
    return "rollback_failed" if request.phase == "back" else "update_failed"


@dataclass(frozen=True)
class _Turns:
    """The box's turns running now, read under the machine's lock right
    before the step decides: those running when the person chose to stop
    replies (`forced_at`), whom they were warned of, and any others."""

    warned: bool
    unwarned: bool

    @property
    def running(self) -> bool:
        return self.warned or self.unwarned


async def _turns_now(
    session: AsyncSession,
    machine: CloudMachine,
    request: BoxUpdateRequest,
    now: datetime,
) -> _Turns:
    """The box's live turns (a turn left running for `TURN_STALE` is a dead
    host's), on `session`, bound to the box's workspace, with the machine
    locked. A box serves only its own workspace (`workspace_on`)."""
    workspace = await workspace_on(session, machine.id)
    agents = await managed_agent_ids(
        session, None if workspace is None else workspace.controller_id
    )
    if not agents:
        return _Turns(False, False)
    started = list(
        await session.scalars(
            select(AgentSessionActivityItem.occurred_at).where(
                AgentSessionActivityItem.agent_id.in_(agents),
                AgentSessionActivityItem.item_id == TURN_ITEM_ID,
                AgentSessionActivityItem.status.in_(("queued", "running")),
                live_turn(now),
            )
        )
    )
    forced = request.forced_at
    warned = forced is not None and any(at <= forced for at in started)
    unwarned = any(forced is None or at > forced for at in started)
    return _Turns(warned, unwarned)


async def _step(
    session: AsyncSession,
    store: CloudMachineStore,
    request: BoxUpdateRequest,
    machine: CloudMachine | None,
    turns: _Turns,
    now: datetime,
) -> bool:
    """One request one step on, the machine locked and `turns` read under
    that lock. True when the turns the person was warned of are to be
    stopped, in this transaction."""
    if machine is None or machine.state == "deleted":
        _finish(session, request, "failed", now, "not_available")
        return False
    if await held(session, machine):
        _finish(session, request, "failed", now, "stopped")
        return False
    if request.state in ("waiting", "still_busy"):
        if _runs(machine, request.target_image):
            _finish(session, request, "done", now)
            return False
        if now - request.started_at >= WAIT_AT_MOST:
            # Never forced, never left waiting for good: it ends and says why,
            # its agents still busy or the operator never heard from.
            _finish(
                session,
                request,
                "failed",
                now,
                "stayed_busy" if turns.running else "not_available",
            )
            return False
        rollout = await read_rollout(session, now)
        if rollout.target is not None and _runs(machine, rollout.target):
            # The rollout's target went back to what the box runs: nothing to do.
            _finish(session, request, "done", now)
            return False
        if rollout.target is not None and rollout.target != request.target_image:
            if rollout.open:
                # A newer version the rollout takes presses for: the same
                # request, moved to it, its mode kept.
                request.target_image = rollout.target
                request.updated_at = now
            else:
                _finish(
                    session,
                    request,
                    "failed",
                    now,
                    "newer_testing" if rollout.testing else "not_available",
                )
                return False
        if rollout.target is not None and not rollout.open:
            if rollout.on_hold:
                _finish(session, request, "failed", now, "not_available")
                return False
            if request.closed_since is None:
                request.closed_since = now
                request.updated_at = now
            if now - request.closed_since >= CLOSED_FOR:
                _finish(session, request, "failed", now, "not_available")
            return False
        if request.closed_since is not None:
            request.closed_since = None
            request.updated_at = now
        asleep = _asleep(machine)
        # Stopped: only turns the person was warned of, and only when nothing
        # else runs. A turn nobody was warned of (one that started after the
        # choice) is waited for, never cut.
        interrupt = (
            not asleep and request.may_interrupt and turns.warned and not turns.unwarned
        )
        if not asleep and turns.running and not interrupt:
            if request.mode == "now" and not request.downgraded:
                # Asked from a dialog that showed no agent busy, and one has
                # begun replying since: it waits, and the device list says so.
                request.downgraded = True
                request.updated_at = now
            if (
                request.state == "waiting"
                and request.wait_until is not None
                and now >= request.wait_until
            ):
                request.state = "still_busy"
                request.updated_at = now
            return False
        if (
            rollout.target is None
            or rollout.seen_at is None
            or now - rollout.seen_at > OPERATOR_HEARD_WITHIN
        ):
            return False  # the operator hasn't been heard from just now: wait for it
        await _advisory_lock(session, "box-update-now-in-flight")
        if await _in_flight(session, besides=request.id) >= IN_FLIGHT_LIMIT:
            # Its turn comes when one finishes; counted, so a full cluster shows.
            record_update_now("waiting_for_slot", "none")
            return False
        request.was_asleep = asleep
        request.previous_image = running_image(machine) or request.previous_image
        _to_restarting(request, "forward", now)
        if not asleep:
            _sleep(store, session, machine, now)
        return interrupt
    if request.state == "ready_on_wake":
        rollout = await read_rollout(session, now)
        if now - request.updated_at >= READY_ON_WAKE_FOR:
            # Not woken for a month: closed quietly; its next wake is the
            # automatic rollout's to watch, as any box's.
            _finish(session, request, "done", now)
            return False
        if rollout.target is not None and rollout.target != request.target_image:
            # The rollout has moved on past the version pressed for: the box is
            # its now, checked by its own wake watch; nothing more to check here.
            _finish(session, request, "done", now)
            return False
        if machine.desired_state == "running":
            # Woken (a message, its owner): the same start check, and move
            # back, as a box woken for its update.
            request.state = "starting"
            request.woken_at = now
            request.updated_at = now
        return False
    if request.state == "restarting":
        woken = machine.desired_state == "running"
        held_too_long = (
            request.wake_held_at is not None and now - request.wake_held_at > WAKE_HOLD
        )
        if (
            request.action_id is None
            and woken
            and request.phase == "forward"
            and await _moved_by_the_rollout(session, machine, request, now)
        ):
            # The automatic rollout moved it while it slept for the press (and
            # Core woke it on the new version): the same start check as a box
            # moved for the press, never a failed update.
            request.state = "starting"
            request.woken_at = now
            request.updated_at = now
            return False
        if request.action_id is None:
            if held_too_long:
                # A message has waited its longest: the box wakes where it was.
                _wake(store, session, machine, now)
                _finish(session, request, "failed", now, _failed_move(request))
            elif woken:
                # Woken before it could be moved (a wake past its hold, or its
                # owner): it runs where it was.
                _finish(session, request, "failed", now, _failed_move(request))
            elif machine.state == "stopped" or (
                # A box Core gave up starting (its own start timeout) stays in
                # `error`, with no pod, once asked to sleep: as good as
                # stopped for the move (the operator still checks it's at 0).
                machine.state == "error" and machine.desired_state == "stopped"
            ):
                request.action_id = uuid4().hex
                request.action_at = now
                request.updated_at = now
            elif (
                request.stopping_at is not None
                and now - request.stopping_at > STOP_WITHIN
            ):
                _wake(store, session, machine, now)
                _finish(session, request, "failed", now, _failed_move(request))
            return False
        if request.action_result is None:
            timed_out = (
                request.action_at is not None and now - request.action_at > MOVE_WITHIN
            )
            if woken or held_too_long or timed_out:
                # Its result is no longer taken, and the operator may have
                # moved the box all the same: nothing is said of where it is
                # until it is seen running there.
                request.action_result = "failed"
                request.action_failed_at = None
                if request.was_asleep and request.wake_held_at is None and not woken:
                    _finish(session, request, "failed", now, "move_unconfirmed")
                    return False
                if request.phase == "back":
                    _wake(store, session, machine, now)
                    _finish(session, request, "failed", now, "rollback_failed")
                    return False
                _wake(store, session, machine, now)
                request.state = "starting"
                request.woken_at = now
                request.updated_at = now
            return False
        if request.action_result == "failed":
            if request.phase == "forward" and (
                not request.was_asleep or request.wake_held_at is not None
            ):
                # The operator says it didn't move it: woken, and seen
                # running where it was before anyone is told so.
                _wake(store, session, machine, now)
                request.state = "starting"
                request.woken_at = now
                request.updated_at = now
                return False
            if not request.was_asleep or request.wake_held_at is not None:
                _wake(store, session, machine, now)
            _finish(session, request, "failed", now, _failed_move(request))
            return False
        if request.was_asleep and request.wake_held_at is None:
            # Moved, not woken for it: it's checked when it next wakes.
            request.state = "ready_on_wake"
            request.updated_at = now
            return False
        _wake(store, session, machine, now)
        request.state = "starting"
        request.woken_at = now
        request.updated_at = now
        return False
    # starting: on the target (`forward`), or back on its old image (`back`),
    # which the device list then says only once it is seen to run again.
    reported_since = (
        machine.heartbeat_at is not None
        and request.woken_at is not None
        and machine.heartbeat_at >= request.woken_at
    )
    started_on = (
        request.target_image
        if request.phase == "forward"
        else request.previous_image or "-"
    )
    # Running the rollout's newer target (it moved the box on meanwhile) is
    # as good as the version pressed for.
    newer = (
        (await read_rollout(session, now)).target
        if request.phase == "forward"
        else None
    )
    if (
        (_runs(machine, started_on) or (newer is not None and _runs(machine, newer)))
        and reported_since
        and (
            machine.state == "ready"
            # Asleep again on the new version counts for a move forward; back
            # on the old one must be seen ready, or nothing claims it.
            or (request.phase == "forward" and machine.desired_state == "stopped")
        )
    ):
        if request.phase == "forward":
            _finish(session, request, "done", now)
        else:
            _finish(session, request, "failed", now, "start_failed")
        return False
    if (
        request.phase == "forward"
        and request.action_result == "failed"
        and request.previous_image is not None
        and _runs(machine, request.previous_image)
        and reported_since
        and machine.state == "ready"
    ):
        # Its move unanswered, and seen running where it was: nothing changed.
        _finish(session, request, "failed", now, "update_failed")
        return False
    late = request.woken_at is not None and now - request.woken_at > START_WITHIN
    # `error` counts only once reported since its wake: a box moved back from
    # `error` still shows it until its old version starts.
    if request.phase == "back" and (
        (machine.state == "error" and reported_since) or late
    ):
        logger.error(
            "A box moved back after its owner's update didn't start on its "
            "old image either"
        )
        _finish(session, request, "failed", now, "rollback_failed")
        return False
    if request.phase == "back":
        return False  # back on its old version: waits for it, or `late`, above
    if machine.state == "error" or late:
        if request.previous_image is None:
            _finish(session, request, "failed", now, "rollback_failed")
            return False
        logger.error(
            "A box didn't start on its new image after its owner's update; "
            "moving it back"
        )
        _to_restarting(request, "back", now)
        request.was_asleep = False
        _sleep(store, session, machine, now)
    return False


async def _audit_outcome(
    session: AsyncSession,
    key: KeyedIdKey | None,
    machine: CloudMachine | None,
    request: BoxUpdateRequest,
) -> None:
    await record_server_audit_event(
        session,
        actor_user_id=None,
        action=ServerAuditAction.HOSTED_BOX_UPDATE_NOW,
        target_type="box",
        target_id=None
        if key is None or machine is None
        else box_keyed_id(key, machine),
        details={
            "phase": "outcome",
            "mode": request.mode,
            "outcome": request.state,
            "error": request.error,
        },
    )


async def advance(
    session_factory: async_sessionmaker[AsyncSession],
    request_id: str,
    post_as_agent: PostAsAgent,
    notify: NotifyEnded | None,
    key: KeyedIdKey | None,
    now: datetime,
) -> str | None:
    """One request one step on, in a transaction of its own bound to the
    box's workspace: the machine locked, its turns read under that lock, the
    step decided, and any turns it stops marked interrupted, all in that one
    transaction, so a crash can't put the box to sleep with its stopped turns
    unmarked. Its rooms are told after the commit. Its state after, None
    when it isn't under way."""
    with no_tenant():
        async with session_factory() as session:
            found = await session.get(BoxUpdateRequest, request_id)
            machine_id = None if found is None else found.machine_id
            row = (
                None
                if machine_id is None
                else await session.get(CloudMachine, machine_id)
            )
            bound = None if row is None else row.tenant_id
            await session.commit()
    if machine_id is None:
        return None
    with tenant_scope(bound) if bound is not None else no_tenant():
        async with session_factory() as session:
            store = CloudMachineStore()
            machine = await store.locked(session, machine_id)
            request = await session.get(
                BoxUpdateRequest,
                request_id,
                populate_existing=True,
                with_for_update=True,
            )
            if request is None or request.state not in ACTIVE:
                owed = None if request is None else request.alert_due
                await session.commit()
                if request is not None and owed is not None and machine is not None:
                    await _settle_alert(
                        session_factory, key, machine, request, owed, now
                    )
                return None
            turns = (
                _Turns(False, False)
                if machine is None
                else await _turns_now(session, machine, request, now)
            )
            asleep_before = request.state == "restarting" and request.action_id is None
            starting_before = request.state == "starting"
            woken_at = request.woken_at
            interrupt = await _step(session, store, request, machine, turns, now)
            stopped = (
                await _mark_interrupted(session, machine, request, now)
                if interrupt and machine is not None
                else []
            )
            if (
                asleep_before
                and request.action_id is not None
                and machine is not None
                and request.stopping_at is not None
                and not request.was_asleep
            ):
                # Seen stopped: a reply that started after Core asked it to
                # sleep (a message that reached it meanwhile) is lost with
                # it. It is marked and its room told at once, as a stopped
                # reply is, so the loss is explained.
                late = await _mark_interrupted(
                    session, machine, request, now, started_after=request.stopping_at
                )
                stopped += late
                interrupt = interrupt or bool(late)
            if (
                starting_before
                and request.state == "restarting"
                and request.phase == "back"
                and machine is not None
                and woken_at is not None
            ):
                # Put to sleep to move it back: what it began on the new
                # version since its wake is cut, so marked and told.
                cut = await _mark_interrupted(
                    session, machine, request, now, started_after=woken_at
                )
                stopped += cut
                interrupt = interrupt or bool(cut)
            state = request.state
            if state in ("done", "failed"):
                await _audit_outcome(session, key, machine, request)
                request.alert_due = (
                    "raise"
                    if state == "failed" and (request.error or "") in FAILURE_ALERTS
                    else "clear"
                )
            error = request.error
            box = None if key is None or machine is None else box_keyed_id(key, machine)
            if interrupt:
                await _audit_replies_stopped(session, box, len(stopped))
            ending = None
            if (
                state == "failed"
                and request.notified_at is None
                and machine is not None
            ):
                # Marked in the same commit: its owner is told at most once.
                request.notified_at = now
                names = await release_names(session)
                image = running_image(machine)
                ending = _Ending(
                    machine.owner_id,
                    machine.tenant_id or "",
                    error,
                    request.was_asleep,
                    None if image is None else named_release(names, image),
                )
            await session.commit()
    if ending is not None and notify is not None and ending.tenant_id:
        try:
            await notify(
                owner_id=ending.owner_id,
                tenant_id=ending.tenant_id,
                error=ending.error,
                was_asleep=ending.was_asleep,
                version=ending.version,
            )
        except Exception as exc:
            logger.warning(
                "An owner wasn't told their update didn't finish (%s)",
                type(exc).__name__,
            )
    if state in ("done", "failed") and machine is not None:
        await _settle_alert(
            session_factory,
            key,
            machine,
            request,
            "raise"
            if state == "failed" and (error or "") in FAILURE_ALERTS
            else "clear",
            now,
        )
    if stopped and bound is not None:
        await _tell_rooms(session_factory, bound, stopped, post_as_agent)
    return state


async def _audit_replies_stopped(
    session: AsyncSession, box: str | None, stopped: int
) -> None:
    """Record how many replies a forced update stopped, in the transaction
    that stops them: a number, never whose or where."""
    await record_server_audit_event(
        session,
        actor_user_id=None,
        action=ServerAuditAction.HOSTED_BOX_UPDATE_NOW,
        target_type="box",
        target_id=box,
        details={"phase": "replies_stopped", "replies_stopped": stopped},
    )


#: The alert each failure that leaves the team something to look at raises.
FAILURE_ALERTS: Mapping[str, Condition] = {
    "start_failed": Condition.BOX_UPDATE_MOVED_BACK,
    "rollback_failed": Condition.BOX_UPDATE_STUCK,
    "update_failed": Condition.BOX_UPDATE_NOT_MOVED,
    "move_unconfirmed": Condition.BOX_UPDATE_NOT_MOVED,
}


async def _alert_outcome(
    session_factory: async_sessionmaker[AsyncSession],
    box: str,
    state: str,
    error: str | None,
    now: datetime,
) -> None:
    """Raise the team's alert for an update that didn't start on the new
    version (moved back, or stuck on neither), so the card's "we've been
    alerted" is true; clear both once a later update of the box finishes."""
    if state == "failed":
        condition = FAILURE_ALERTS.get(error or "")
        if condition is not None:
            await apply_alert(session_factory, Verdict(condition, box, True), now)
        return
    for condition in FAILURE_ALERTS.values():
        await apply_alert(session_factory, Verdict(condition, box, False), now)


async def _settle_alert(
    session_factory: async_sessionmaker[AsyncSession],
    key: KeyedIdKey | None,
    machine: CloudMachine,
    request: BoxUpdateRequest,
    owed: str,
    now: datetime,
) -> None:
    """Raise or clear the alert a request's end owes, then mark it settled.
    One that can't be (no keyed-id key, or the write fails) stays owed for
    the next pass: an alert is never lost after the commit."""
    if key is None:
        logger.error(
            "An owner's update owes the team an alert, but no keyed-id key is "
            "loaded to name the box; it's kept until one is"
        )
        return
    try:
        await _alert_outcome(
            session_factory,
            box_keyed_id(key, machine),
            "failed" if owed == "raise" else "done",
            request.error,
            now,
        )
    except Exception as exc:
        logger.warning(
            "An owner's update's alert wasn't written (%s); tried again next pass",
            type(exc).__name__,
        )
        return
    with no_tenant():
        async with session_factory() as session:
            await session.execute(
                update(BoxUpdateRequest)
                .where(BoxUpdateRequest.id == request.id)
                .values(alert_due=None)
            )
            await session.commit()


#: A turn stopped for an update: what its room is told by.
_Stopped = tuple[str, str, str | None, str | None, str | None, str | None]


async def _mark_interrupted(
    session: AsyncSession,
    machine: CloudMachine,
    request: BoxUpdateRequest,
    now: datetime,
    *,
    started_after: datetime | None = None,
) -> list[_Stopped]:
    """Mark interrupted, on `session` (bound to the box's workspace, the only
    one a box serves, in the step's own transaction), the box's live turns
    that were running when the person chose to stop replies (`forced_at`).
    A turn left running for `TURN_STALE` is a dead host's, and gets nothing.
    Each stopped turn as its room is told of it."""
    workspace = await workspace_on(session, machine.id)
    if (
        workspace is None
        or workspace.controller_id is None
        or machine.tenant_id is None
    ):
        return []
    agents = select(AgentDefinition.agent_id).where(
        AgentDefinition.tenant_id == machine.tenant_id,
        AgentDefinition.controller_id == workspace.controller_id,
    )
    conditions = [
        AgentSessionActivityItem.tenant_id == machine.tenant_id,
        AgentSessionActivityItem.item_id == TURN_ITEM_ID,
        AgentSessionActivityItem.status.in_(("queued", "running")),
        live_turn(now),
        AgentSessionActivityItem.agent_id.in_(agents),
    ]
    if started_after is not None:
        # Turns that began after Core asked the box to sleep: already lost.
        conditions.append(AgentSessionActivityItem.occurred_at > started_after)
    elif request.forced_at is not None:
        conditions.append(AgentSessionActivityItem.occurred_at <= request.forced_at)
    result = await session.execute(
        update(AgentSessionActivityItem)
        .where(*conditions)
        .values(
            status="interrupted",
            revision=AgentSessionActivityItem.revision + 1,
        )
        .returning(
            AgentSessionActivityItem.agent_id,
            AgentSessionActivityItem.turn_id,
            AgentSessionActivityItem.command_id,
            AgentSessionActivityItem.room_id,
            AgentSessionActivityItem.thread_id,
            AgentSessionActivityItem.message_id,
        )
    )
    stopped: list[_Stopped] = [tuple(row) for row in result.all()]  # type: ignore[misc]
    if stopped:
        # A stopped turn no longer waits on anyone: its open requests close
        # with it, so no card is left asking for an answer nobody can use.
        await session.execute(
            update(ApprovalRequest)
            .where(
                ApprovalRequest.tenant_id == machine.tenant_id,
                ApprovalRequest.state == "open",
                ApprovalRequest.turn_id.in_([row[1] for row in stopped]),
                ApprovalRequest.agent_id.in_({row[0] for row in stopped}),
            )
            .values(state="closed")
        )
    return stopped


async def _tell_rooms(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    stopped: list[_Stopped],
    post_as_agent: PostAsAgent,
) -> None:
    """Tell each stopped turn's room, as the agent, in `UPDATE_NOTICE_TEXT`,
    under the key the box's own line would use when it comes back, so the
    room gets one line. A line that fails is logged: the turn reads
    interrupted either way."""
    for agent_id, turn_id, command_id, room_id, thread_id, message_id in stopped:
        if room_id is None or command_id is None:
            continue
        try:
            event_id = await post_as_agent(
                tenant_id,
                agent_id,
                room_id,
                UPDATE_NOTICE_TEXT,
                thread_root_id=None if thread_id == message_id else thread_id,
                client_txn_id=restart_notice_key(command_id),
            )
            if event_id is not None:
                async with tenant_session(session_factory, tenant_id) as db:
                    await record_audit_event(
                        db,
                        tenant_id=tenant_id,
                        actor_user_id=None,
                        action=AuditAction.AGENT_RESTART_NOTICE_POSTED,
                        target_type="agent",
                        target_id=agent_id,
                        details={
                            "by": "update_now",
                            "room_id": room_id,
                            "turn_id": turn_id,
                            "command_id": command_id,
                            "event_id": event_id,
                        },
                    )
                    await db.commit()
        except Exception:
            logger.exception(
                "Could not tell room %s that turn %s was stopped", room_id, turn_id
            )


async def sweep_update_requests(
    session_factory: async_sessionmaker[AsyncSession],
    post_as_agent: PostAsAgent,
    notify: NotifyEnded | None,
    key: KeyedIdKey | None,
    now: datetime,
) -> dict[str, str | None]:
    """One pass over every request under way, oldest first, each in
    transactions of its own, so one failing leaves the rest. Each one's
    state after."""
    with no_tenant():
        async with session_factory() as session:
            ids = list(
                await session.scalars(
                    select(BoxUpdateRequest.id)
                    .where(
                        BoxUpdateRequest.state.in_(ACTIVE)
                        | BoxUpdateRequest.alert_due.is_not(None)
                    )
                    .order_by(BoxUpdateRequest.started_at, BoxUpdateRequest.id)
                )
            )
            await session.commit()
    after: dict[str, str | None] = {}
    for request_id in ids:
        try:
            after[request_id] = await advance(
                session_factory, request_id, post_as_agent, notify, key, now
            )
        except Exception as exc:
            logger.error(
                "Box update request %s failed a step (%s)",
                request_id,
                type(exc).__name__,
            )
    return after


def update_now_pass(
    session_factory: async_sessionmaker[AsyncSession],
    post_as_agent: PostAsAgent,
    notify: NotifyEnded | None,
    key: KeyedIdKey | None,
) -> Callable[[datetime], Awaitable[dict[str, str | None]]]:
    """The owners' updates as one step of the hosted sweep's pass. `notify`
    emails an owner whose update didn't finish."""

    async def run(now: datetime) -> dict[str, str | None]:
        return await sweep_update_requests(
            session_factory, post_as_agent, notify, key, now
        )

    return run


# ── The operator's `update` action ──────────────────────────────────────────


@dataclass(frozen=True)
class ClaimedUpdate:
    action_id: str
    machine_id: str
    box_keyed_id: str
    namespace: str
    lease_seconds: int
    claim_token: str
    # `forward`: to the rollout's target, which the operator chooses, so long
    # as it is still `target_image` (`sha256:` and 12 hex characters), the
    # version pressed for; or that one, if the operator still allows it.
    # `back`: to `image_digest`, the box's previous image, which it must
    # still allow.
    direction: Literal["forward", "back"]
    image_digest: str | None
    target_image: str | None


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def claim_update(
    session: AsyncSession, key: KeyedIdKey, now: datetime
) -> ClaimedUpdate | None:
    """The oldest `update` action not yet answered whose lease is free,
    claimed for `LEASE`. One whose box is no longer asleep, or is held, is
    answered `failed` here instead (the sweep takes it from there). The
    caller commits."""
    await _advisory_lock(session, "box-update-now-claims")
    requests = (
        await session.scalars(
            select(BoxUpdateRequest)
            .where(
                BoxUpdateRequest.state == "restarting",
                BoxUpdateRequest.action_id.is_not(None),
                BoxUpdateRequest.action_result.is_(None),
            )
            .order_by(BoxUpdateRequest.action_at, BoxUpdateRequest.id)
            .with_for_update(skip_locked=True)
        )
    ).all()
    for request in requests:
        if request.action_lease_until is not None and request.action_lease_until > now:
            continue
        machine = await session.get(
            CloudMachine, request.machine_id, populate_existing=True
        )
        if (
            machine is None
            or await held(session, machine)
            or machine.desired_state != "stopped"
            or machine.backend != "box"
        ):
            request.action_result = "failed"
            request.action_failed_at = None
            request.updated_at = now
            continue
        if request.phase == "back" and request.previous_image is None:
            request.action_result = "failed"
            request.updated_at = now
            continue
        token = secrets.token_urlsafe(24)
        request.action_claim = _token_hash(token)
        request.action_lease_until = now + LEASE
        request.updated_at = now
        assert request.action_id is not None
        return ClaimedUpdate(
            action_id=request.action_id,
            machine_id=machine.id,
            box_keyed_id=box_keyed_id(key, machine),
            namespace=await current_box_namespace(session, key, machine),
            lease_seconds=int(LEASE.total_seconds()),
            claim_token=token,
            direction="back" if request.phase == "back" else "forward",
            image_digest=request.previous_image if request.phase == "back" else None,
            target_image=request.target_image if request.phase == "forward" else None,
        )
    return None


async def is_update_action(session: AsyncSession, action_id: str) -> bool:
    found = await session.scalar(
        select(func.count())
        .select_from(BoxUpdateRequest)
        .where(BoxUpdateRequest.action_id == action_id)
    )
    return bool(found)


async def record_update_result(
    session: AsyncSession,
    key: KeyedIdKey,
    *,
    action_id: str,
    result: str,
    namespace: str,
    failed_at: str | None,
    claim_token: str,
    now: datetime,
) -> None:
    """The operator's result for an `update` action, checked strictly: the
    current claim's token, the box's namespace, and a step it names only
    when it failed. Raises `ProvisionRefused` with a fixed phrase otherwise.
    The caller commits; the sweep wakes the box or fails the update."""
    if result not in ("done", "failed"):
        raise ProvisionRefused(422, "Unknown result.")
    if result == "failed" and failed_at not in ACTION_FAILED_AT:
        raise ProvisionRefused(422, "Unknown step.")
    if result == "done" and failed_at is not None:
        raise ProvisionRefused(422, "A finished update names no failed step.")
    request: BoxUpdateRequest | None = await session.scalar(
        select(BoxUpdateRequest)
        .where(BoxUpdateRequest.action_id == action_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if request is None:
        raise ProvisionRefused(404, "No such update.")
    if request.state != "restarting" or request.action_result is not None:
        raise ProvisionRefused(409, "This update already has its result.")
    if request.action_claim is None or not hmac.compare_digest(
        request.action_claim, _token_hash(claim_token)
    ):
        raise ProvisionRefused(409, "This isn't the update's current claim.")
    machine = await session.get(
        CloudMachine, request.machine_id, populate_existing=True
    )
    if machine is None or namespace != await current_box_namespace(
        session, key, machine
    ):
        raise ProvisionRefused(422, "The namespace isn't this update's.")
    request.action_result = result
    request.action_failed_at = failed_at
    request.updated_at = now
    if result == "failed":
        logger.warning(
            "The operator didn't move a box for its owner's update (%s)", failed_at
        )

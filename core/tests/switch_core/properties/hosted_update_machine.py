"""A Hypothesis state machine for Core's half of `hosted.rollout-spares-running`.

The box operator moves a box to a new image only while it sleeps, so for an
update with a deadline Core puts awake boxes to sleep (`visibility/
box_updates.py`): never while a turn runs, except a `critical` update's box
still busy `CRITICAL_CUT_IN` past its deadline. Core never sees a turn: it
reads the controller's reports (`sessions_running`, every so often) and the
box's last activity (`active_at`, which a message moves). So here the turns
are the truth the machine keeps, and Core's view of them is what it learns.

People's boxes run on an older image. An update is published, at a severity;
messages reach the boxes, and a message to a box that is up starts a turn
there; turns end; each box's controller reports what runs on it, when it
reports; the update sweep tells owners and stops boxes; the box scaler takes
a stopped box to 0 (which ends any turn on it) and brings a woken one back on
the new image; time passes.

Checked at every stop the sweep makes:

- no turn runs on the box, unless the update is critical and at least
  `CRITICAL_CUT_IN` past its deadline;
- the update has a deadline (a `low` one never stops a box), and it has
  passed;
- the owner was told first, once per box and image.
"""

from __future__ import annotations

import contextlib
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import hypothesis.strategies as st
from hypothesis import event
from hypothesis.errors import InvalidArgument
from hypothesis.stateful import precondition, rule
from sqlalchemy import select

from switch_core.db.models import CloudMachine, User
from switch_core.db.session_scope import tenant_session
from switch_core.gateway.cloud_controllers import (
    record_controller_status,
    wake_controller_machine,
)
from switch_core.visibility.box_facts import BOX_KEY
from switch_core.visibility.box_updates import (
    CUT_IN,
    DEADLINES,
    TURN_QUIET,
    StoredPendingUpdates,
    TurnActivity,
    UpdateTarget,
    digest_of,
    sweep_box_updates,
)
from tests.switch_core.hosted_machine_helpers import link_controller, seed_machine
from tests.switch_core.properties.hosted_core import (
    HostedMachine,
    hosted_config,
    make_member,
    make_workspace,
    scalars,
)

WORKSPACE = "ws-a"
PEOPLE = ("p0", "p1")
OLD = "registry.example/box@sha256:" + "1" * 64
IMAGES = (
    "registry.example/box@sha256:" + "2" * 64,
    "registry.example/box@sha256:" + "3" * 64,
)

COVERAGE: Counter[str] = Counter()

SHOULD_REACH = (
    "an owner is told of an update",
    "a quiet box is stopped for an update",
    "a stop waits for a turn",
    "a critical update cuts into a turn past its grace",
    "a box wakes on the new image",
)


def note(what: str) -> None:
    COVERAGE[what] += 1
    with contextlib.suppress(InvalidArgument):
        event(what)


@dataclass
class Box:
    person: User
    machine_id: str
    controller_id: str
    started_at: datetime
    turn: bool = False
    last_turn_at: datetime | None = None


class HostedUpdate(HostedMachine):
    def set_up(self) -> None:
        self.run(make_workspace(self.factory, WORKSPACE))
        self.enter(hosted_config(hosted_pool_size=0), [WORKSPACE])
        self.boxes = [
            self.run(self._box(self.run(make_member(self.factory, name, [WORKSPACE]))))
            for name in PEOPLE
        ]
        self.target: UpdateTarget | None = None
        # Every update published, oldest first: a box is handled at the highest
        # urgency among those it hasn't had (Niall's stacked rule).
        self.targets: list[UpdateTarget] = []
        self.told: Counter[tuple[str, str]] = Counter()

    async def _box(self, person: User) -> Box:
        async with tenant_session(self.factory, WORKSPACE) as session:
            machine = await seed_machine(
                session,
                owner_id=person.id,
                state="ready",
                desired_state="running",
                stop_reason=None,
                revision=1,
                backend="box",
            )
            machine.heartbeat = {BOX_KEY: {"image": digest_of(OLD)}}
            controller = await link_controller(session, machine)
            await session.commit()
            return Box(person, machine.id, controller.id, datetime.now(UTC))

    async def _machine(self, box: Box) -> CloudMachine:
        (machine,) = await scalars(
            self.factory, select(CloudMachine).where(CloudMachine.id == box.machine_id)
        )
        assert isinstance(machine, CloudMachine)
        return machine

    # ── The update ────────────────────────────────────────────────────────

    @precondition(lambda self: self.target is None or self.target.image == IMAGES[0])
    @rule(severity=st.sampled_from(["critical", "critical", "high", "low"]))
    def an_update_is_published(self, severity: str) -> None:
        image = IMAGES[0] if self.target is None else IMAGES[1]
        self.target = UpdateTarget(image, severity, datetime.now(UTC))  # type: ignore[arg-type]
        self.targets.append(self.target)

    # ── The boxes ─────────────────────────────────────────────────────────

    @rule(pick=st.integers(min_value=0, max_value=len(PEOPLE) - 1))
    def a_message_arrives(self, pick: int) -> None:
        """A message for one of the box's agents: it wakes a sleeping box,
        keeps an awake one awake, and on a box that is up starts a turn at
        once. The controller tells Core only at its next report."""
        box = self.boxes[pick]

        async def go() -> None:
            async with tenant_session(self.factory, WORKSPACE) as session:
                await wake_controller_machine(
                    session, box.controller_id, datetime.now(UTC), "message"
                )
                await session.commit()
            machine = await self._machine(box)
            if machine.state == "ready" and machine.desired_state == "running":
                box.turn = True
                box.last_turn_at = datetime.now(UTC)

        self.run(go())

    @rule(pick=st.integers(min_value=0, max_value=len(PEOPLE) - 1))
    def a_turn_ends(self, pick: int) -> None:
        box = self.boxes[pick]
        if box.turn:
            box.turn = False
            box.last_turn_at = datetime.now(UTC)

    @rule(pick=st.integers(min_value=0, max_value=len(PEOPLE) - 1))
    def the_controller_reports(self, pick: int) -> None:
        """What runs on the box now, as its controller reports it."""
        box = self.boxes[pick]

        async def go() -> None:
            machine = await self._machine(box)
            if machine.state != "ready":
                return
            async with tenant_session(self.factory, WORKSPACE) as session:
                await record_controller_status(
                    session,
                    box.controller_id,
                    {
                        "sessions_running": 1 if box.turn else 0,
                        "started_at": box.started_at.isoformat(),
                    },
                )
                await session.commit()

        self.run(go())

    @rule()
    def the_scaler_catches_up(self) -> None:
        """A box wanted stopped goes to 0, and whatever ran on it stops; a
        box wanted running comes up, on the operator's image if it slept."""

        async def go() -> None:
            for box in self.boxes:
                async with tenant_session(self.factory, WORKSPACE) as session:
                    machine = await session.get(
                        CloudMachine, box.machine_id, with_for_update=True
                    )
                    assert machine is not None
                    if machine.desired_state != "running":
                        machine.state = "stopped"
                        if box.turn:
                            box.turn = False
                            box.last_turn_at = datetime.now(UTC)
                    elif machine.state == "stopped":
                        machine.state = "ready"
                        box.started_at = datetime.now(UTC)
                        if self.target is not None:
                            machine.heartbeat = {
                                **(machine.heartbeat or {}),
                                BOX_KEY: {"image": digest_of(self.target.image)},
                            }
                            note("a box wakes on the new image")
                    await session.commit()

        self.run(go())

    # ── The sweep ─────────────────────────────────────────────────────────

    async def _turns_of(
        self, machine_ids: Mapping[str, Any], _now: datetime
    ) -> dict[str, TurnActivity]:
        by_id = {box.machine_id: box for box in self.boxes}
        return {
            machine_id: TurnActivity(
                running=by_id[machine_id].turn, last_at=by_id[machine_id].last_turn_at
            )
            for machine_id in machine_ids
        }

    async def _notify(self, **told: Any) -> None:
        assert self.target is not None
        (box,) = [b for b in self.boxes if b.person.id == told["owner_id"]]
        self.told[(box.machine_id, self.target.image)] += 1
        note("an owner is told of an update")

    def _as_handled(self, running: str | None) -> tuple[str, datetime]:
        """The urgency a box running `running` is handled at, and its deadline:
        the highest urgency among the updates it hasn't had, with the newest
        update's deadline counted at that urgency, never later than any of
        those updates' own (the model's own reading of the stacked rule)."""
        assert self.target is not None
        on = max(
            (i for i, t in enumerate(self.targets) if running == digest_of(t.image)),
            default=-1,
        )
        missed = self.targets[on + 1 :] or [self.target]
        rank = {"low": 0, "high": 1, "critical": 2}
        severity = max((t.severity for t in missed), key=rank.__getitem__)
        newest = missed[-1]
        deadline = min(
            [newest.published_at + DEADLINES[severity], *(t.deadline() for t in missed)]
        )
        return severity, deadline

    @rule()
    def the_update_sweep_runs(self) -> None:
        turns = {box.machine_id: box.turn for box in self.boxes}
        by_id = {box.machine_id: box for box in self.boxes}
        running = {
            box.machine_id: (
                (self.run(self._machine(box)).heartbeat or {}).get(BOX_KEY) or {}
            ).get("image")
            for box in self.boxes
        }
        now = datetime.now(UTC)
        result = self.run(
            sweep_box_updates(
                self.factory,
                StoredPendingUpdates(self.factory, self.target),
                self._turns_of,
                self._notify,
                now,
            )
        )
        for machine_id, count in self.told.items():
            assert count == 1, f"{machine_id} was told {count} times"
        for machine_id in result.waiting:
            if turns[machine_id]:
                note("a stop waits for a turn")
        for machine_id in result.stopped:
            assert self.target is not None
            severity, deadline = self._as_handled(running[machine_id])
            if not turns[machine_id]:
                box = by_id[machine_id]
                is_quiet = now - box.started_at >= TURN_QUIET and (
                    box.last_turn_at is None or now - box.last_turn_at >= TURN_QUIET
                )
                assert is_quiet or now >= deadline, (
                    f"{machine_id} was stopped before its deadline without being quiet"
                )
                if (
                    now >= deadline
                    and not is_quiet
                    and UpdateTarget(self.target.image, severity, now).tells_owners()  # type: ignore[arg-type]
                ):
                    assert self.told[(machine_id, self.target.image)] == 1, (
                        f"{machine_id} was stopped at its deadline before its owner was told"
                    )
                note("a quiet box is stopped for an update")
                continue
            grace_over = now >= deadline + CUT_IN
            assert grace_over, (
                f"a box handled as {severity} was stopped mid-turn ({machine_id}), "
                f"{now - deadline} past its deadline"
            )
            note("a critical update cuts into a turn past its grace")

    @rule(
        seconds=st.sampled_from(
            [30, 90, 4 * 60, 11 * 60, 3600, 12 * 3600, 3 * 24 * 3600]
        )
    )
    def time_passes(self, seconds: int) -> None:
        self.time_passes_by(timedelta(seconds=seconds))

    @precondition(lambda self: self.target is not None)
    @rule(minutes=st.sampled_from([-2, 1, 5, 14, 20]))
    def time_reaches_the_deadline(self, minutes: int) -> None:
        """Time moves to just around the update's deadline, where the stops
        and the cut-in grace are decided, which plain steps rarely land in."""
        assert self.target is not None
        deadline = self.target.deadline()
        by = deadline + timedelta(minutes=minutes) - datetime.now(UTC)
        if by > timedelta(0):
            self.time_passes_by(by)

    def time_passes_by(self, by: timedelta) -> None:
        self.run(self.core.age(by))
        for box in self.boxes:
            box.started_at -= by
            if box.last_turn_at is not None:
                box.last_turn_at -= by
        self.targets = [
            UpdateTarget(t.image, t.severity, t.published_at - by) for t in self.targets
        ]
        if self.target is not None:
            self.target = self.targets[-1]


def machine_on(url: str) -> type[HostedUpdate]:
    """The machine, on the database at `url`."""
    return type("HostedUpdateOn", (HostedUpdate,), {"url": url})

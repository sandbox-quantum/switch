"""The history checks in `properties/history/hosted_migration.py`: the end states of a move done, rolled back before
and after its flip, and held for its copy pass them, and each fails with one bug planted."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

_PATH = Path(__file__).parents[4] / "properties" / "history" / "hosted_migration.py"
_SPEC = importlib.util.spec_from_file_location("history_hosted_migration", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
mig = importlib.util.module_from_spec(_SPEC)
sys.modules["history_hosted_migration"] = mig
_SPEC.loader.exec_module(mig)

PERSON = "user-ada"
MACHINE = "m-ada"
INSTANCE, VOLUME = "i-0e2e0e2e0e2e0e2e0", "vol-0e2e0e2e0e2e0e2e0"
HOME, OTHER = "ws-home", "ws-other"
V1_HOME, V1_OTHER, BOX_HOME, BOX_OTHER = (
    "c-v1-home",
    "c-v1-other",
    "c-box-home",
    "c-box-other",
)
START = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
TO_DONE = [
    "freezing",
    "frozen",
    "snapshot",
    "flipped",
    "holding",
    "held",
    "copied",
    "released",
    "done",
]


def _keyed(user_id: str) -> str:
    return f"agents-user-{user_id}"


def _steps(*steps: str, person: str = PERSON) -> list[Any]:
    actions = {"freezing": "hosted.migration_started", "done": "hosted.migration_done"}
    actions["rolled_back"] = "hosted.migration_rolled_back"
    return [
        mig.StepEvent(
            _keyed(person),
            actions.get(step, "hosted.migration_step"),
            step,
            START + timedelta(minutes=i),
            i,
        )
        for i, step in enumerate(steps)
    ]


def _history(step: str, steps: list[str], rolled_back_from: str | None = None) -> Any:
    """The move at `step`, its audit `steps`, and what the step leaves: two workspaces, two agents each."""
    flipped = step in mig.AFTER_FLIP or step in ("done", "cleaned")
    history = mig.History(owner_of=_keyed)
    history.moves = {
        PERSON: mig.Move(PERSON, MACHINE, step, rolled_back_from, INSTANCE, VOLUME)
    }
    if step == "done":
        machine = mig.Machine(
            MACHINE, PERSON, "box", "ready", "running", None, None, None
        )
        on = {HOME: BOX_HOME, OTHER: BOX_OTHER}
        history.revoked = {V1_HOME, V1_OTHER}
    elif step == "rolled_back":
        machine = mig.Machine(
            MACHINE, PERSON, "vm", "ready", "running", None, INSTANCE, VOLUME
        )
        on = {HOME: V1_HOME, OTHER: V1_OTHER}
        if rolled_back_from in mig.AFTER_FLIP:
            history.named_for_removal = {MACHINE}
    else:
        machine = mig.Machine(
            MACHINE,
            PERSON,
            "box" if flipped else "vm",
            "stopped",
            "stopped",
            "migration",
            None if flipped else INSTANCE,
            None if flipped else VOLUME,
        )
        on = {HOME: V1_HOME, OTHER: V1_OTHER}
    history.machines = {MACHINE: machine}
    held = step in mig.AFTER_FLIP and step != "released"
    history.workspaces = [
        mig.Workspace(
            MACHINE, ws, BOX_HOME if held and ws == HOME else c, c if held else None
        )
        for ws, c in on.items()
    ]
    history.agents = {
        f"a-{ws}-{n}": mig.Agent(f"a-{ws}-{n}", ws, c)
        for ws, c in on.items()
        for n in (1, 2)
    }
    history.seeded = {a.id: a.tenant_id for a in history.agents.values()}
    history.steps = _steps(*steps)
    return history


def _done() -> Any:
    return _history("done", TO_DONE)


def _rolled_back_after_flip() -> Any:
    return _history(
        "rolled_back", [*TO_DONE[:6], "rolled_back"], rolled_back_from="held"
    )


def _rolled_back_before_flip() -> Any:
    return _history(
        "rolled_back", ["freezing", "frozen", "rolled_back"], rolled_back_from="frozen"
    )


def _held() -> Any:
    return _history("copy_failed", [*TO_DONE[:6], "copy_failed"])


GOOD = {
    "done": _done,
    "rolled back after the flip": _rolled_back_after_flip,
    "rolled back before the flip": _rolled_back_before_flip,
    "held after a failed copy": _held,
}


def _plant(base: Callable[[], Any], change: Callable[[Any], None]) -> Callable[[], Any]:
    def build() -> Any:
        history = base()
        change(history)
        return history

    return build


def _set_machine(**fields: Any) -> Callable[[Any], None]:
    def change(h: Any) -> None:
        h.machines[MACHINE] = replace(h.machines[MACHINE], **fields)

    return change


def _skipped_snapshot(h: Any) -> None:
    h.steps = _steps(*[s for s in TO_DONE if s != "snapshot"])


def _two_runs_interleaved(h: Any) -> None:
    h.steps = _steps(*TO_DONE[:4], "frozen", *TO_DONE[4:])


def _audit_behind(h: Any) -> None:
    h.steps = _steps(*TO_DONE[:-1])


def _retry_before_rollback(h: Any) -> None:
    h.steps.insert(
        3,
        mig.StepEvent(_keyed(PERSON), "hosted.migration_retried", "snapshot", START, 2),
    )
    h.steps = [replace(e, seq=i) for i, e in enumerate(h.steps)]


def _not_named(h: Any) -> None:
    h.named_for_removal = set()


def _hold_left(h: Any) -> None:
    h.workspaces[0] = replace(h.workspaces[0], moving_from_controller_id=V1_HOME)


def _agent_left_behind(h: Any) -> None:
    h.agents["a-ws-home-1"] = replace(h.agents["a-ws-home-1"], controller_id=V1_HOME)


def _agent_gone(h: Any) -> None:
    del h.agents["a-ws-other-2"]


def _agent_new_id(h: Any) -> None:
    agent = h.agents.pop("a-ws-home-2")
    h.agents["a-ws-home-2b"] = replace(agent, id="a-ws-home-2b")


def _second_machine(h: Any) -> None:
    h.machines["m-ada-2"] = mig.Machine(
        "m-ada-2", PERSON, "box", "ready", "running", None, None, None
    )


def _machine_gone(h: Any) -> None:
    h.machines[MACHINE] = replace(h.machines[MACHINE], state="deleted")


PLANTED = {
    "a step skipped": _plant(_done, _skipped_snapshot),
    "two runs' steps interleaved": _plant(_done, _two_runs_interleaved),
    "the audit behind the record": _plant(_done, _audit_behind),
    "a retry before any rollback": _plant(_done, _retry_before_rollback),
    "a move done leaving a v1 machine": _plant(_done, _set_machine(backend="vm")),
    "a rollback leaving the box": _plant(
        _rolled_back_after_flip,
        _set_machine(backend="box", instance_id=None, data_volume_id=None),
    ),
    "a rollback on another disk": _plant(
        _rolled_back_before_flip, _set_machine(data_volume_id="vol-0ffffffffffffffff")
    ),
    "a rollback past the flip with its box not named": _plant(
        _rolled_back_after_flip, _not_named
    ),
    "a held box wanted running": _plant(
        _held, _set_machine(desired_state="running", stop_reason=None)
    ),
    "a move done still holding the agents": _plant(_done, _hold_left),
    "a rollback still holding the agents": _plant(_rolled_back_after_flip, _hold_left),
    "an agent left on the v1 controller": _plant(_done, _agent_left_behind),
    "an agent gone": _plant(_rolled_back_after_flip, _agent_gone),
    "an agent with a new id": _plant(_done, _agent_new_id),
    "a claim granted beside the move": _plant(_held, _second_machine),
    "the moved machine gone": _plant(_done, _machine_gone),
}


@pytest.mark.parametrize("end", sorted(GOOD))
def test_a_consistent_end_state_passes(end: str) -> None:
    assert mig.violations(GOOD[end]()) == []


def test_a_retry_after_a_rollback_past_the_flip_passes() -> None:
    history = _history("done", [*TO_DONE[:6], "rolled_back", "rolled_back", *TO_DONE])
    history.steps[7] = replace(history.steps[7], action="hosted.migration_retried")
    assert mig.violations(history) == []


@pytest.mark.parametrize("planted", sorted(PLANTED))
def test_each_bug_is_found(planted: str) -> None:
    found = mig.violations(PLANTED[planted]())
    assert found, f"{planted}: nothing found"
    assert all(line.startswith("hosted.migration-all-or-back: ") for line in found), (
        found
    )

"""Property tests for `hosted.wake-respects-stop-and-deletion`
(`db/stores/hosted_machine_store.py`, `gateway/cloud_controllers.py`).

Checks:
1. `CloudMachineStore.stop` respects the stop-reason precedence lattice
   (`admin` > `suspended` > `paused` > {`migration`, `turned_off`} >
   `owner`/`idle`) so a lower-precedence stop never weakens a higher-precedence
   hold. A move's hold and a turn-off are peers: neither replaces the other,
   so a turn-off isn't lost to a move (whose finish starts the box) and a
   move's hold isn't loosened by a turn-off.
2. `CloudMachineStore.start` always refuses (`CloudMachineConflict`) boxes held
   by `admin`, `suspended`, `paused`, `migration`, or `turned_off`.
3. `wake_controller_machine` against Postgres wakes an `idle`-sleeping box on
   every trigger, and never wakes an `owner`-stopped, `admin`-stopped,
   `paused`, `turned_off`, `suspended`, `migration`, `retained`, or `deleted`
   box.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import CloudMachine
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineConflict,
    CloudMachineStore,
    idle_sleeping,
)
from switch_core.gateway.cloud_controllers import wake_controller_machine
from tests.switch_core.hosted_machine_helpers import link_controller, seed_machine
from tests.switch_core.properties.hosted_core import make_member, make_workspace

StopReason = Literal[
    "idle", "owner", "paused", "turned_off", "admin", "migration", "suspended"
]
Trigger = Literal["message", "agent_placed", "returned", "provider_setup"]

STOP_REASONS: tuple[StopReason, ...] = (
    "idle",
    "owner",
    "turned_off",
    "migration",
    "paused",
    "suspended",
    "admin",
)

# Precedence tiers: a stop at rank r can only be replaced by a stop at rank >= r.
# `idle` and `owner` share tier 0 (either can replace the other). `migration`
# and `turned_off` share tier 1 but are peers, not interchangeable: within the
# tier a stop is replaced only by the same reason (`PEERS`).
STOP_RANK: dict[StopReason, int] = {
    "idle": 0,
    "owner": 0,
    "turned_off": 1,
    "migration": 1,
    "paused": 2,
    "suspended": 3,
    "admin": 4,
}
PEERS: frozenset[StopReason] = frozenset({"turned_off", "migration"})


def replaces(reason: StopReason, current: StopReason | None) -> bool:
    """Whether a `reason` stop takes the place of a box's `current` one."""
    if current is None:
        return True
    if STOP_RANK[reason] != STOP_RANK[current]:
        return STOP_RANK[reason] > STOP_RANK[current]
    return current not in PEERS or reason == current


START_BLOCKED: frozenset[StopReason] = frozenset(
    {"admin", "suspended", "paused", "migration", "turned_off"}
)


def _fake_machine(
    *,
    desired_state: str = "running",
    stop_reason: str | None = None,
    state: str = "ready",
) -> CloudMachine:
    now = datetime.now(UTC)
    return CloudMachine(
        id="m-prop",
        owner_id="u-prop",
        backend="box",
        state=state,
        desired_state=desired_state,
        stop_reason=stop_reason,
        revision=1,
        active_at=now,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.property("hosted.wake-respects-stop-and-deletion")
@given(sequence=st.lists(st.sampled_from(STOP_REASONS), min_size=1, max_size=10))
def test_stop_reason_precedence_never_weakens_a_hold(
    sequence: list[StopReason],
) -> None:
    """Applying any sequence of `CloudMachineStore.stop` calls never lets a
    lower-precedence stop overwrite a higher-precedence stop."""
    store = CloudMachineStore()
    machine = _fake_machine()
    now = datetime.now(UTC)
    max_rank = -1
    for reason in sequence:
        before: StopReason | None = machine.stop_reason  # type: ignore[assignment]
        store.stop(machine, reason, now)
        assert machine.desired_state == "stopped"
        assert machine.stop_reason is not None
        current_rank = STOP_RANK[machine.stop_reason]  # type: ignore[index]
        assert current_rank >= max_rank
        max_rank = current_rank
        assert machine.stop_reason == (reason if replaces(reason, before) else before)


@pytest.mark.property("hosted.wake-respects-stop-and-deletion")
@pytest.mark.parametrize(
    ("first", "then"), [("turned_off", "migration"), ("migration", "turned_off")]
)
def test_a_moves_hold_and_a_turn_off_never_replace_each_other(
    first: StopReason, then: StopReason
) -> None:
    """The example Hypothesis found against the total order this property
    once assumed (`turned_off`, then `migration`), and its mirror: whichever
    holds the box first stays."""
    store = CloudMachineStore()
    machine = _fake_machine()
    now = datetime.now(UTC)
    store.stop(machine, first, now)
    store.stop(machine, then, now)
    assert (machine.desired_state, machine.stop_reason) == ("stopped", first)


@pytest.mark.property("hosted.wake-respects-stop-and-deletion")
@given(reason=st.sampled_from(STOP_REASONS))
def test_start_refuses_every_non_owner_hold(reason: StopReason) -> None:
    """`CloudMachineStore.start` raises `CloudMachineConflict` for `admin`,
    `suspended`, `paused`, `migration`, and `turned_off` holds, leaving the
    hold intact."""
    store = CloudMachineStore()
    machine = _fake_machine(
        desired_state="stopped", stop_reason=reason, state="stopped"
    )
    now = datetime.now(UTC)
    assert idle_sleeping(machine) is (reason == "idle")
    if reason in START_BLOCKED:
        with pytest.raises(CloudMachineConflict):
            store.start(machine, now)
        assert machine.desired_state == "stopped"
        assert machine.stop_reason == reason
    else:
        store.start(machine, now)
        assert machine.desired_state == "running"
        assert machine.stop_reason is None


@pytest.mark.property("hosted.wake-respects-stop-and-deletion")
@pytest.mark.parametrize(
    ("desired_state", "stop_reason", "should_wake"),
    [
        ("stopped", "idle", True),
        ("stopped", "owner", False),
        ("stopped", "admin", False),
        ("stopped", "paused", False),
        ("stopped", "turned_off", False),
        ("stopped", "suspended", False),
        ("stopped", "migration", False),
        ("retained", "idle", False),
        ("retained", "owner", False),
        ("deleted", "owner", False),
    ],
)
@pytest.mark.parametrize(
    "trigger", ["message", "agent_placed", "returned", "provider_setup"]
)
async def test_automatic_wake_only_wakes_idle_sleeping_box(
    session_factory: async_sessionmaker[AsyncSession],
    desired_state: str,
    stop_reason: str,
    should_wake: bool,
    trigger: Trigger,
) -> None:
    """Across all 4 automatic wake triggers, `wake_controller_machine` wakes
    an `idle`-sleeping box and leaves owner-stopped, admin-stopped, paused,
    suspended, migrating, retained, and deleted boxes untouched."""
    ws = "ws-wake-prop"
    await make_workspace(session_factory, ws)
    user = await make_member(session_factory, "wake-owner", [ws])
    now = datetime.now(UTC)
    async with tenant_session(session_factory, ws) as session:
        machine = await seed_machine(
            session,
            owner_id=user.id,
            state="deleted" if desired_state == "deleted" else "stopped",
            desired_state=desired_state,
            stop_reason=stop_reason,
            revision=1,
            backend="box",
        )
        controller = await link_controller(session, machine)
        await session.commit()
        machine_id = machine.id
        controller_id = controller.id

    async with tenant_session(session_factory, ws) as session:
        await wake_controller_machine(session, controller_id, now, trigger)
        await session.commit()

    async with tenant_session(session_factory, ws) as session:
        after: Any = await session.scalar(
            select(CloudMachine).where(CloudMachine.id == machine_id)
        )
        assert after is not None
        if should_wake:
            assert after.desired_state == "running"
            assert after.stop_reason is None
        else:
            assert after.desired_state == desired_state
            assert after.stop_reason == stop_reason

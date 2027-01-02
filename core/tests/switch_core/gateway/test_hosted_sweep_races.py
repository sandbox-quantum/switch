"""The batched sweeps decide under the machine's lock on what holds then.

Each pass first reads every box as it is when the pass starts, to lock only
the boxes it will change. Placing an agent doesn't take the machine's lock
while it writes the agent (`create_agent` commits the wake, or the bumped
activity, before registering it), and lifting a suspension doesn't either.
So what a box serves and its owner's suspension are read again once it is
locked, and the sweep decides on those: these place an agent, and lift a
suspension, between the pass's first read and the lock.

And the update sweep's wakes: a box owed a wake but still asleep on its old
image isn't locked to be asked, as `wake_after_update` would leave it as it
is anyway.

Run as the role Core runs as in production, which row-level security
applies to; written as the database's owner.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentSessionActivityItem,
    CloudMachine,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.box_update_store import record_stopped
from switch_core.db.stores.hosted_machine_store import CloudMachineStore
from switch_core.gateway.hosted_controller import sweep_hosted_machines
from switch_core.tenant_context import no_tenant, tenant_scope
from switch_core.visibility.box_facts import BOX_KEY
from switch_core.visibility.box_updates import (
    Pending,
    UpdateTarget,
    box_update_pass,
    sweep_box_updates,
    wake_may_change,
)
from tests.conftest import RLSHarness
from tests.switch_core.hosted_machine_helpers import (
    link_controller,
    place_managed_agent,
    seed_machine,
)

OLD_DIGEST = "sha256:" + "a" * 64
TARGET_DIGEST = "sha256:" + "b" * 64
TARGET = UpdateTarget(f"registry.example/box@{TARGET_DIGEST}", "low", datetime.now(UTC))
CONFIG: Any = SimpleNamespace(
    hosted_idle_stop_minutes=30,
    hosted_disk_retention_days=7,
    hosted_onboarding_grace_hours=0,
)


@dataclass(frozen=True)
class Db:
    setup: async_sessionmaker[AsyncSession]
    sweep: async_sessionmaker[AsyncSession]


@pytest_asyncio.fixture
async def db(rls_harness: RLSHarness) -> AsyncIterator[Db]:
    with tenant_scope(TENANT_ZERO_ID):
        yield Db(rls_harness.owner, rls_harness.restricted)


async def _box(
    db: Db, *, suspended: bool = False, agent: bool = False, **fields: Any
) -> tuple[str, str]:
    """A box in workspace zero, its controller enrolled (with an agent on it,
    if `agent`), `fields` set on its row: its id and its controller's."""
    async with db.setup() as session:
        owner = User(
            name="u",
            email=f"u-{uuid.uuid4().hex[:10]}@example.test",
            role="user",
            suspended_at=datetime.now(UTC) if suspended else None,
            suspended_by_role="admin" if suspended else None,
        )
        session.add(owner)
        await session.commit()
        owner_id = owner.id
    async with tenant_session(db.setup, TENANT_ZERO_ID) as session:
        machine = await seed_machine(
            session,
            owner_id=owner_id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
            backend="box",
        )
        controller = await link_controller(session, machine)
        if agent:
            await place_managed_agent(
                session,
                owner_id=owner_id,
                controller_id=controller.id,
                name=f"agent-{uuid.uuid4().hex[:8]}",
            )
        for name, value in fields.items():
            setattr(machine, name, value)
        await session.commit()
        return machine.id, controller.id


async def _machine(db: Db, machine_id: str) -> CloudMachine:
    async with db.setup() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine is not None
        return machine


async def _sweep(db: Db) -> None:
    with no_tenant():
        async with db.sweep() as session:
            await sweep_hosted_machines(
                session,
                db.sweep,
                CONFIG,
                None,  # type: ignore[arg-type]
                datetime.now(UTC),
            )
            await session.commit()


def _before_the_lock(
    monkeypatch: pytest.MonkeyPatch, machine_id: str, meanwhile: Any
) -> None:
    """Run `meanwhile` once, just before the sweep locks `machine_id`."""
    original = CloudMachineStore.locked
    done: list[bool] = []

    async def locked(
        self: CloudMachineStore, session: AsyncSession, wanted: str
    ) -> CloudMachine | None:
        if wanted == machine_id and not done:
            done.append(True)
            await meanwhile()
        return await original(self, session, wanted)

    monkeypatch.setattr(CloudMachineStore, "locked", locked)


def _asleep() -> dict[str, Any]:
    """Asleep after an idle stop: with no agent on it, the sweep retains it."""
    return {"state": "stopped", "desired_state": "stopped", "stop_reason": "idle"}


async def test_an_asleep_box_with_no_agent_is_retained(db: Db) -> None:
    """What the race below would do, uncaught."""
    machine_id, _ = await _box(db, **_asleep())
    await _sweep(db)
    assert (await _machine(db, machine_id)).desired_state == "retained"


async def test_an_agent_placed_before_the_lock_keeps_the_box(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine_id, controller_id = await _box(db, **_asleep())

    async def place() -> None:
        machine = await _machine(db, machine_id)
        async with tenant_session(db.setup, TENANT_ZERO_ID) as session:
            await place_managed_agent(
                session,
                owner_id=machine.owner_id,
                controller_id=controller_id,
                name=f"agent-{uuid.uuid4().hex[:8]}",
            )
            await session.commit()

    _before_the_lock(monkeypatch, machine_id, place)
    await _sweep(db)
    machine = await _machine(db, machine_id)
    assert (machine.desired_state, machine.stop_reason) == ("stopped", "idle")


def _busy() -> dict[str, Any]:
    """Awake and in use: only its owner's suspension puts it to sleep."""
    now = datetime.now(UTC)
    return {
        "active_at": now - timedelta(hours=1),
        "heartbeat": {
            "controllers": {"w": {"at": now.isoformat(), "sessions_running": 1}}
        },
    }


async def test_a_suspended_owners_box_in_use_is_put_to_sleep(db: Db) -> None:
    """What the race below would do, uncaught."""
    machine_id, _ = await _box(db, suspended=True, agent=True, **_busy())
    await _sweep(db)
    machine = await _machine(db, machine_id)
    assert (machine.desired_state, machine.stop_reason) == ("stopped", "idle")


async def test_a_suspension_lifted_before_the_lock_keeps_the_box_awake(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine_id, _ = await _box(db, suspended=True, agent=True, **_busy())

    async def lift() -> None:
        machine = await _machine(db, machine_id)
        async with db.setup() as session:
            await session.execute(
                update(User)
                .where(User.id == machine.owner_id)
                .values(suspended_at=None, suspended_by_role=None)
            )
            await session.commit()

    _before_the_lock(monkeypatch, machine_id, lift)
    await _sweep(db)
    machine = await _machine(db, machine_id)
    assert (machine.desired_state, machine.stop_reason) == ("running", None)


# ── Wakes owed ───────────────────────────────────────────────────────────────


def _row(**fields: Any) -> CloudMachine:
    return CloudMachine(**fields)


@pytest.mark.parametrize(
    ("machine", "may_change"),
    [
        (None, True),
        (_row(state="deleted", desired_state="stopped", stop_reason="idle"), True),
        (_row(state="ready", desired_state="running", stop_reason=None), True),
        (_row(state="stopped", desired_state="stopped", stop_reason="paused"), True),
        (
            _row(
                state="stopped",
                desired_state="stopped",
                stop_reason="idle",
                heartbeat={BOX_KEY: {"image": TARGET_DIGEST}},
            ),
            True,
        ),
        (
            _row(
                state="stopped",
                desired_state="stopped",
                stop_reason="idle",
                heartbeat={BOX_KEY: {"image": OLD_DIGEST}},
            ),
            False,
        ),
        (
            _row(state="stopped", desired_state="stopped", stop_reason="idle"),
            False,
        ),
    ],
)
def test_only_a_box_still_asleep_on_an_older_image_is_left_unasked(
    machine: CloudMachine | None, may_change: bool
) -> None:
    assert wake_may_change(machine, TARGET, set()) is may_change


class _NoneBehind:
    async def read(self, now: datetime) -> Pending:
        return Pending(TARGET, [], False)


async def _no_turns(served: Any, now: datetime) -> dict:
    return {}


async def _no_notice(**notice: Any) -> None:
    raise AssertionError("nothing is due a notice")


async def test_a_box_owed_a_wake_is_locked_only_when_its_wake_can_change(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    asleep = _asleep()
    moved, _ = await _box(db, heartbeat={BOX_KEY: {"image": TARGET_DIGEST}}, **asleep)
    waiting, _ = await _box(db, heartbeat={BOX_KEY: {"image": OLD_DIGEST}}, **asleep)
    woken_by_a_message, _ = await _box(db, heartbeat={BOX_KEY: {"image": OLD_DIGEST}})
    async with db.setup() as session:
        for machine_id in (moved, waiting, woken_by_a_message):
            await record_stopped(
                session, machine_id, TARGET.image, "low", datetime.now(UTC)
            )
        await session.commit()
    original = CloudMachineStore.locked
    asked: list[str] = []

    async def locked(
        self: CloudMachineStore, session: AsyncSession, machine_id: str
    ) -> CloudMachine | None:
        asked.append(machine_id)
        return await original(self, session, machine_id)

    monkeypatch.setattr(CloudMachineStore, "locked", locked)
    with no_tenant():
        result = await sweep_box_updates(
            db.sweep, _NoneBehind(), _no_turns, _no_notice, datetime.now(UTC)
        )
    assert sorted(asked) == sorted([moved, woken_by_a_message])
    assert result.woken == [moved]
    assert (await _machine(db, waiting)).desired_state == "stopped"
    # Asked again next pass once it runs the target: its wake is still owed.
    async with db.setup() as session:
        machine = await session.get(CloudMachine, waiting)
        assert machine is not None
        machine.heartbeat = {BOX_KEY: {"image": TARGET_DIGEST}}
        await session.commit()
    with no_tenant():
        again = await sweep_box_updates(
            db.sweep, _NoneBehind(), _no_turns, _no_notice, datetime.now(UTC)
        )
    assert again.woken == [waiting]


# ── A turn that starts during the update pass ────────────────────────────────


async def _behind_with_agent(db: Db) -> tuple[str, str]:
    """An awake box on the old image, up two hours, its controller reporting
    no session: quiet, so either rule could stop it. Its id and its agent's."""
    now = datetime.now(UTC)
    machine_id, controller_id = await _box(
        db,
        active_at=now - timedelta(hours=2),
        heartbeat={
            BOX_KEY: {"image": OLD_DIGEST},
            "controllers": {
                "w": {
                    "at": now.isoformat(),
                    "sessions_running": 0,
                    "started_at": (now - timedelta(hours=2)).isoformat(),
                }
            },
        },
    )
    machine = await _machine(db, machine_id)
    async with tenant_session(db.setup, TENANT_ZERO_ID) as session:
        definition = await place_managed_agent(
            session,
            owner_id=machine.owner_id,
            controller_id=controller_id,
            name=f"agent-{uuid.uuid4().hex[:8]}",
        )
        await session.commit()
        return machine_id, definition.agent_id


async def _start_turn(db: Db, agent_id: str, status: str) -> None:
    now = datetime.now(UTC)
    async with tenant_session(db.setup, TENANT_ZERO_ID) as session:
        session.add(
            AgentSessionActivityItem(
                tenant_id=TENANT_ZERO_ID,
                agent_id=agent_id,
                session_id="s1",
                turn_id=f"t-{uuid.uuid4().hex[:8]}",
                item_id="turn",
                kind="turn",
                revision=1,
                status=status,
                title="",
                text="",
                occurred_at=now,
                updated_at=now,
            )
        )
        await session.commit()


async def _nobody(**notice: Any) -> None:
    return None


@pytest.mark.parametrize(
    ("severity", "status"),
    [
        # Past a critical deadline: stopped once no turn runs.
        ("critical", "running"),
        # A low update long before its deadline: stopped only while quiet,
        # which a turn just now, even finished, is not.
        ("low", "running"),
        ("low", "completed"),
    ],
)
async def test_a_turn_started_while_the_pass_works_keeps_its_box_awake(
    db: Db, monkeypatch: pytest.MonkeyPatch, severity: str, status: str
) -> None:
    """Two boxes behind, both quiet as the pass starts. Just before the
    first is locked, a turn starts on the other: the first is stopped, the
    other left awake (QA's repro)."""
    boxes = dict([await _behind_with_agent(db), await _behind_with_agent(db)])
    target = UpdateTarget(
        f"registry.example/box@{TARGET_DIGEST}",
        severity,  # type: ignore[arg-type]
        datetime.now(UTC) - timedelta(minutes=1),
    )
    original = CloudMachineStore.locked
    first: list[str] = []

    async def locked(
        self: CloudMachineStore, session: AsyncSession, machine_id: str
    ) -> CloudMachine | None:
        if not first:
            first.append(machine_id)
            (other,) = [m for m in boxes if m != machine_id]
            await _start_turn(db, boxes[other], status)
        return await original(self, session, machine_id)

    monkeypatch.setattr(CloudMachineStore, "locked", locked)
    with no_tenant():
        result = await box_update_pass(db.sweep, target, _nobody)(datetime.now(UTC))
    (other,) = [m for m in boxes if m != first[0]]
    assert result.stopped == first
    assert other in result.waiting
    assert (await _machine(db, other)).desired_state == "running"


async def test_asleep_boxes_with_agents_and_awake_boxes_in_use_are_never_locked(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an agent on an asleep box there is nothing to release, and an
    awake box in use isn't idle: the lifecycle sweep leaves both as they are,
    unlocked. The asleep box with no agent beside them is locked and
    retained."""
    kept = [(await _box(db, agent=True, **_asleep()))[0] for _ in range(3)]
    in_use = [(await _box(db, agent=True, **_busy()))[0] for _ in range(3)]
    empty, _ = await _box(db, **_asleep())
    original = CloudMachineStore.locked
    asked: list[str] = []

    async def locked(
        self: CloudMachineStore, session: AsyncSession, machine_id: str
    ) -> CloudMachine | None:
        asked.append(machine_id)
        return await original(self, session, machine_id)

    monkeypatch.setattr(CloudMachineStore, "locked", locked)
    await _sweep(db)
    assert asked == [empty]
    assert (await _machine(db, empty)).desired_state == "retained"
    for machine_id in kept:
        machine = await _machine(db, machine_id)
        assert (machine.desired_state, machine.stop_reason) == ("stopped", "idle")
    for machine_id in in_use:
        machine = await _machine(db, machine_id)
        assert (machine.desired_state, machine.stop_reason) == ("running", None)

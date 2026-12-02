"""While a person is being deleted or reset, nothing claims them a box.

Between the teardown marking a person's box deleted and the remover claiming
its removal, every way a box reaches a person must refuse them: sign-in
warming, `/ensure` (and so the dashboard and Console), the warm pool, and the
revival of their cleaned-up row, which would cancel the removal and put a new
box on the old disk. Once a start-over finishes, the next box is new. Against
a real database, through the reset routes and the claim path itself.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import CloudMachine, HostedPoolBox, require_tenant_id
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores import hosted_pool_store
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineConflict,
    CloudMachineStore,
    lock_claims,
)
from switch_core.gateway.cloud_controllers import wake_controller_machine
from switch_core.gateway.hosted_machines import ensure_machine, warm_after_sign_in
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.visibility.box_provision import box_namespace_for, pool_pick_for
from switch_core.visibility.box_removal import removal_state
from switch_core.visibility.dependencies import process_keyed_id_key
from switch_core.visibility.keyed_id import KeyedIdKind
from tests.conftest import TEST_KEYRING
from tests.switch_core.gateway.test_reset_test_account import (
    _app,
    _box,
    _client,
    _removal_runs,
    _scaler_stops,
    _solo_workspace,
)
from tests.switch_core.hosted_machine_helpers import link_controller, no_revoke

REVISION = "r7"


def _settings(tenant_id: str) -> HostedControllerSettings:
    return HostedControllerSettings(
        allowed_tenant_ids=[tenant_id],
        allowed_user_ids=["*"],
        token="x" * 32,
        agent_api_endpoint="https://switch.example.com/api/agent",
    )


def _config(pool: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        keyring=TEST_KEYRING,
        hosted_idle_stop_minutes=0,
        hosted_disk_retention_days=7,
        hosted_launch_capacity=20,
        hosted_launch_capacity_per_workspace=0,
        hosted_boxes_per_person=0,
        hosted_pool_size=pool,
        hosted_agents_enabled=True,
        hosted_provisions_per_minute=5,
        hosted_box_ceiling=50,
        gateway_onboarding_enabled=True,
    )


async def _start_over_waiting(
    session_factory, user_id, email, solo, *, removal_pending
):
    """Start-over begun and still waiting: the box wanted deleted, and with
    `removal_pending` already counted deleted with its disk named for removal,
    which nobody has claimed yet (the window a revival would cancel)."""
    machine_id = await _box(session_factory, solo, user_id)
    app, _, _ = _app(session_factory, enabled=True)
    async with _client(app, user_id, email, solo) as client:
        first = await client.post("/auth/me/start-over", json={"email": email})
        assert first.json()["finished"] is False
        if removal_pending:
            await _scaler_stops(session_factory, machine_id)
            again = await client.post("/auth/me/start-over", json={"email": email})
            assert again.json()["finished"] is False
    return app, machine_id


async def _rows(session_factory, user_id: str) -> list[tuple[str, str, str]]:
    async with session_factory() as session:
        rows = await session.scalars(
            select(CloudMachine).where(CloudMachine.owner_id == user_id)
        )
        return sorted((m.id, m.state, m.desired_state) for m in rows)


async def _ensure(session_factory, user_id: str, tenant_id: str, *, pool: int = 0):
    async with tenant_session(session_factory, tenant_id) as session:
        try:
            return await ensure_machine(
                session, session_factory, user_id, _config(pool), _settings(tenant_id)
            )
        finally:
            await session.commit()


@pytest.mark.parametrize("removal_pending", [False, True])
async def test_ensure_claims_nothing_while_the_person_is_being_reset(
    session_factory: async_sessionmaker[AsyncSession], removal_pending: bool
) -> None:
    user_id, email, solo, _ = await _solo_workspace(session_factory)
    _, machine_id = await _start_over_waiting(
        session_factory, user_id, email, solo, removal_pending=removal_pending
    )
    before = await _rows(session_factory, user_id)
    with pytest.raises(CloudMachineConflict):
        await _ensure(session_factory, user_id, solo)
    assert await _rows(session_factory, user_id) == before
    async with session_factory() as session:
        if removal_pending:
            # Not cancelled: the removal still stands for the remover.
            assert await removal_state(session, machine_id) == "pending"


async def test_sign_in_warming_starts_nothing_while_the_person_is_being_reset(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, email, solo, _ = await _solo_workspace(session_factory)
    await _start_over_waiting(
        session_factory, user_id, email, solo, removal_pending=True
    )
    before = await _rows(session_factory, user_id)
    await warm_after_sign_in(
        session_factory, user_id, solo, _config(), _settings(solo)
    )  # logs and never raises
    assert await _rows(session_factory, user_id) == before


async def test_the_pool_hands_out_nothing_while_the_person_is_being_reset(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, email, solo, _ = await _solo_workspace(session_factory)
    await _start_over_waiting(
        session_factory, user_id, email, solo, removal_pending=True
    )
    key = process_keyed_id_key()
    assert key is not None
    async with session_factory() as session:
        await hosted_pool_store.record_operator(
            session,
            template_revision=REVISION,
            capabilities=["box_keyed_names", "pool", "bind"],
            now=datetime.now(UTC),
        )
        (box_id,) = await hosted_pool_store.request_boxes(session, 1, datetime.now(UTC))
        assert await hosted_pool_store.mark_waiting(
            session,
            box_id,
            namespace=box_namespace_for(key.keyed_id(KeyedIdKind.BOX, box_id)),
            template_revision=REVISION,
            now=datetime.now(UTC),
        )
        await session.commit()
    with pytest.raises(CloudMachineConflict):
        await _ensure(session_factory, user_id, solo, pool=1)
    async with session_factory() as session:
        box = await session.get(HostedPoolBox, box_id)
        assert box is not None and box.state == "waiting"
    # Nor straight through the claim, the one place every path goes.
    async with tenant_session(session_factory, solo) as session:
        await lock_claims(session)
        with pytest.raises(CloudMachineConflict):
            await CloudMachineStore().claim(
                session,
                session_factory,
                owner_id=user_id,
                capacity=20,
                now=datetime.now(UTC),
                revoke=no_revoke,
                per_workspace=0,
                per_person=0,
                pool_pick=pool_pick_for(_config(1), _settings(require_tenant_id())),  # type: ignore[arg-type]
            )
        await session.rollback()


async def test_once_start_over_finishes_the_old_row_is_never_brought_back(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, email, solo, _ = await _solo_workspace(session_factory)
    app, machine_id = await _start_over_waiting(
        session_factory, user_id, email, solo, removal_pending=True
    )
    await _removal_runs(session_factory, machine_id)
    async with _client(app, user_id, email, solo) as client:
        done = await client.post("/auth/me/start-over", json={"email": email})
    assert done.json()["finished"] is True
    async with session_factory() as session:
        assert await removal_state(session, machine_id) == "gone"
        assert not await CloudMachineStore()._revivable(session, user_id)


@pytest.mark.parametrize("removal_pending", [False, True])
@pytest.mark.parametrize("trigger", ["message", "agent_placed"])
async def test_a_message_or_placement_never_wakes_a_box_being_deleted(
    session_factory: async_sessionmaker[AsyncSession],
    removal_pending: bool,
    trigger: str,
) -> None:
    """The wake path, the one way a box starts without a claim: a box whose
    owner is being deleted is wanted deleted, which it never wakes."""
    user_id, email, solo, _ = await _solo_workspace(session_factory)
    machine_id = await _box(session_factory, solo, user_id)
    async with tenant_session(session_factory, solo) as session:
        machine = await CloudMachineStore().get(session, machine_id)
        assert machine is not None
        controller_id = (await link_controller(session, machine)).id
        # Asleep, as `turned_off` for another workspace, which a wake would start.
        machine.desired_state, machine.stop_reason = "stopped", "turned_off"
        await session.commit()
    app, _, _ = _app(session_factory, enabled=True)
    async with _client(app, user_id, email, solo) as client:
        first = await client.post("/auth/me/start-over", json={"email": email})
        assert first.json()["finished"] is False
        if removal_pending:
            await _scaler_stops(session_factory, machine_id)
    before = await _rows(session_factory, user_id)
    async with tenant_session(session_factory, solo) as session:
        found = await wake_controller_machine(
            session,
            controller_id,
            datetime.now(UTC),
            trigger,  # type: ignore[arg-type]
        )
        await session.commit()
    if not removal_pending:
        # Reached, not skipped: once the box counts deleted, its revoked
        # controller leads to no machine at all.
        assert found is not None and found.id == machine_id
    assert await _rows(session_factory, user_id) == before
    assert all(desired == "deleted" for _, _, desired in before)

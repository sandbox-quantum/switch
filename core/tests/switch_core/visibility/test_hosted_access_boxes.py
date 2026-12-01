"""Pause, turn-off and suspension with a box per workspace.

A pause and a suspension are about the person, so they reach every box they
have; a turn-off is one workspace's, so it reaches only the box there.
Against Postgres, with the fixtures of `test_hosted_access.py`.
"""

from __future__ import annotations

from datetime import UTC, datetime

from switch_core.db.audit import ServerAuditAction
from switch_core.db.stores.hosted_machine_store import (
    lift_box_suspension,
    suspend_boxes,
)
from switch_core.tenant_context import no_tenant
from tests.conftest import RLSHarness
from tests.switch_core.visibility.test_hosted_access import (
    FakeRevoker,
    _access,
    _box,
    _machine,
    _server_entries,
    _set_state,
    _world,
)


async def _boxes(rls_harness: RLSHarness, user_id: str, tenants: list[str]):
    """One box per workspace, each with its workspace's controller."""
    made = [await _box(rls_harness, user_id, [tenant]) for tenant in tenants]
    for (machine_id, _), tenant in zip(made, tenants, strict=True):
        assert (await _machine(rls_harness, machine_id)).tenant_id == tenant
    return made


async def test_a_pause_stops_every_box_and_revokes_every_controller(
    rls_harness: RLSHarness,
) -> None:
    user_id, operator_id, tenants = await _world(rls_harness, workspaces=3)
    made = await _boxes(rls_harness, user_id, tenants)
    revoker = FakeRevoker()
    access = _access(rls_harness, revoker)
    # Every box already stopped as the wait reads them (its fake clock runs
    # out at once): done, which needs all of them stopped.
    for machine_id, _ in made:
        await _set_state(rls_harness, machine_id, "stopped")

    request = await access.pause(actor_id=operator_id, user_id=user_id, reason="Misuse")

    for machine_id, _ in made:
        machine = await _machine(rls_harness, machine_id)
        assert machine.desired_state == "stopped" and machine.stop_reason == "paused"
    assert sorted(revoker.revoked) == sorted(c for _, cs in made for c in cs)
    for task in list(access.pending):
        await task
    results = [
        e.details.get("result")
        for e in await _server_entries(rls_harness)
        if (e.details or {}).get("linked_to") == request.event_id
        and e.details.get("phase") == "result"
    ]
    assert results == ["done"]


async def test_a_pause_with_one_box_still_running_is_recorded_failed(
    rls_harness: RLSHarness,
) -> None:
    user_id, operator_id, tenants = await _world(rls_harness, workspaces=2)
    made = await _boxes(rls_harness, user_id, tenants)
    access = _access(rls_harness, FakeRevoker())
    request = await access.pause(actor_id=operator_id, user_id=user_id, reason="Misuse")
    await _set_state(rls_harness, made[0][0], "stopped")
    for task in list(access.pending):
        await task
    entries = await _server_entries(rls_harness)
    result = [
        e
        for e in entries
        if (e.details or {}).get("linked_to") == request.event_id
        and e.details.get("phase") == "result"
    ]
    assert [(e.details["result"], e.details.get("step")) for e in result] == [
        ("failed", "scale")
    ]
    assert entries[0].action in set(ServerAuditAction)


async def test_a_resume_leaves_every_box_asleep(rls_harness: RLSHarness) -> None:
    user_id, operator_id, tenants = await _world(rls_harness, workspaces=2)
    made = await _boxes(rls_harness, user_id, tenants)
    access = _access(rls_harness, FakeRevoker())
    await access.pause(actor_id=operator_id, user_id=user_id, reason="Misuse")
    await access.resume(actor_id=operator_id, user_id=user_id, reason="Sorted")
    for machine_id, _ in made:
        machine = await _machine(rls_harness, machine_id)
        assert machine.desired_state == "stopped" and machine.stop_reason == "idle"


async def test_turning_off_stops_only_that_workspaces_box(
    rls_harness: RLSHarness,
) -> None:
    user_id, admin_id, [x, y] = await _world(rls_harness, workspaces=2)
    (box_x, controllers_x), (box_y, _) = await _boxes(rls_harness, user_id, [x, y])
    revoker = FakeRevoker()
    access = _access(rls_harness, revoker)

    await access.set_member(
        actor_id=admin_id, tenant_id=x, user_id=user_id, enabled=False, reason="Left"
    )
    for task in list(access.pending):
        await task

    assert revoker.revoked == controllers_x
    machine_x = await _machine(rls_harness, box_x)
    assert (
        machine_x.desired_state == "stopped" and machine_x.stop_reason == "turned_off"
    )
    machine_y = await _machine(rls_harness, box_y)
    assert machine_y.desired_state == "running" and machine_y.stop_reason is None


async def test_turning_on_wakes_only_that_workspaces_box(
    rls_harness: RLSHarness,
) -> None:
    """Turned off in both workspaces, then on in one: only that box sleeps
    again; the other stays turned off."""
    user_id, admin_id, [x, y] = await _world(rls_harness, workspaces=2)
    (box_x, _), (box_y, _) = await _boxes(rls_harness, user_id, [x, y])
    access = _access(rls_harness, FakeRevoker())
    for tenant in (x, y):
        await access.set_member(
            actor_id=admin_id,
            tenant_id=tenant,
            user_id=user_id,
            enabled=False,
            reason="Off",
        )
    for task in list(access.pending):
        await task

    await access.set_member(
        actor_id=admin_id, tenant_id=x, user_id=user_id, enabled=True, reason="Back"
    )

    assert (await _machine(rls_harness, box_x)).stop_reason == "idle"
    assert (await _machine(rls_harness, box_y)).stop_reason == "turned_off"


async def test_a_suspension_stops_every_box_and_its_lift_releases_each(
    rls_harness: RLSHarness,
) -> None:
    user_id, admin_id, [x, y] = await _world(rls_harness, workspaces=2)
    (box_x, _), (box_y, _) = await _boxes(rls_harness, user_id, [x, y])
    # Y's box is turned off for them: after the lift it stays held as such.
    access = _access(rls_harness, FakeRevoker())
    await access.set_member(
        actor_id=admin_id, tenant_id=y, user_id=user_id, enabled=False, reason="Off"
    )
    for task in list(access.pending):
        await task

    with no_tenant():
        async with rls_harness.owner() as session:
            stopped = await suspend_boxes(session, user_id, datetime.now(UTC))
            await session.commit()
    assert sorted(stopped) == sorted([box_x, box_y])
    for machine_id in (box_x, box_y):
        machine = await _machine(rls_harness, machine_id)
        assert machine.desired_state == "stopped" and machine.stop_reason == "suspended"

    with no_tenant():
        async with rls_harness.owner() as session:
            await lift_box_suspension(
                session, rls_harness.owner, user_id, datetime.now(UTC)
            )
            await session.commit()
    assert (await _machine(rls_harness, box_x)).stop_reason == "idle"
    assert (await _machine(rls_harness, box_y)).stop_reason == "turned_off"


async def test_a_pause_leaves_a_v1_machine_alone_beside_nothing_else(
    rls_harness: RLSHarness,
) -> None:
    """A person still on v1 has that one machine: a pause marks them and
    leaves it running, as before boxes per workspace."""
    user_id, operator_id, tenants = await _world(rls_harness, workspaces=2)
    machine_id, _ = await _box(rls_harness, user_id, tenants, backend="vm")
    revoker = FakeRevoker()
    access = _access(rls_harness, revoker)
    await access.pause(actor_id=operator_id, user_id=user_id, reason="Misuse")
    for task in list(access.pending):
        await task
    machine = await _machine(rls_harness, machine_id)
    assert machine.desired_state == "running" and machine.stop_reason is None
    assert revoker.revoked == []


async def test_a_pause_revokes_a_stray_rows_controller_too(
    rls_harness: RLSHarness,
) -> None:
    """A box from before a box per workspace, its own workspace A, still
    holding B's row and controller: the box serves only A, but a pause
    revokes everything it holds, B's controller included."""
    user_id, operator_id, [a, b] = await _world(rls_harness, workspaces=2)
    machine_id, controllers = await _box(rls_harness, user_id, [a, b])
    assert (await _machine(rls_harness, machine_id)).tenant_id == a
    revoker = FakeRevoker()
    access = _access(rls_harness, revoker)
    await access.pause(actor_id=operator_id, user_id=user_id, reason="Misuse")
    assert sorted(revoker.revoked) == sorted(controllers)
    assert {tenant for tenant, _ in revoker.revoked} == {a, b}


async def test_a_lifted_suspension_keeps_an_older_box_turned_off_in_its_own_workspace(
    rls_harness: RLSHarness,
) -> None:
    """An older box in A still holding B's row serves only A: turned off in A,
    it stays held as turned off once a suspension is lifted, whatever B's
    leftover row says."""
    user_id, admin_id, [a, b] = await _world(rls_harness, workspaces=2)
    machine_id, _ = await _box(rls_harness, user_id, [a, b])
    access = _access(rls_harness, FakeRevoker())
    await access.set_member(
        actor_id=admin_id, tenant_id=a, user_id=user_id, enabled=False, reason="Off"
    )
    for task in list(access.pending):
        await task
    with no_tenant():
        async with rls_harness.owner() as session:
            await suspend_boxes(session, user_id, datetime.now(UTC))
            await session.commit()
        async with rls_harness.owner() as session:
            await lift_box_suspension(
                session, rls_harness.owner, user_id, datetime.now(UTC)
            )
            await session.commit()
    assert (await _machine(rls_harness, machine_id)).stop_reason == "turned_off"

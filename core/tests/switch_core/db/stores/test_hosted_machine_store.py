import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from switch_core.db.models import (
    TENANT_ZERO_ID,
    CloudMachine,
    TenantMember,
    User,
)
from switch_core.db.stores.hosted_machine_store import (
    MACHINE_BEING_REMOVED,
    MACHINE_NEEDS_ADMIN,
    MACHINE_NEEDS_ATTENTION,
    MACHINE_STOPPED_BY_ADMIN,
    MACHINE_TURNED_OFF,
    MACHINE_WORKSPACES_FULL,
    MAX_MACHINE_WORKSPACES,
    CloudMachineConflict,
    CloudMachineStore,
    admin_stopped,
    claim_conflict,
    ever_hosted,
    idle_sleeping,
    lock_claims,
    machine_starting,
    owner_stopped,
    workspaces_on,
)
from switch_core.db.tenant_lookup import tenants_of_cloud_machine
from switch_core.tenant_context import tenant_scope
from tests.switch_core.hosted_machine_helpers import (
    add_tenant,
    link_controller,
    seed_machine,
)

TENANT_B = "tenant-b"
OTHER_WORKSPACES = [f"workspace-{index}" for index in range(MAX_MACHINE_WORKSPACES)]


@pytest.fixture
async def factory(session_factory):
    async with session_factory() as session:
        session.add_all(
            [
                User(
                    id=owner,
                    name=owner,
                    email=f"{owner}@example.com",
                    role="user",
                    password_hash="unused",
                )
                for owner in ("owner-a", "owner-b", "owner-c")
            ]
        )
        for tenant_id in (TENANT_B, *OTHER_WORKSPACES):
            await add_tenant(session, tenant_id)
        await session.commit()
    return session_factory


async def _no_revoke(session, tenant_id, controller_id) -> None:
    """No controller to revoke: these claims revive nothing that had one."""


async def claim_both(factory, owner_id, capacity=2):
    """The owner's machine claimed with the bound workspace, and that workspace's row on it."""
    async with factory() as session:
        await lock_claims(session)
        found = await CloudMachineStore().claim(
            session,
            factory,
            owner_id=owner_id,
            capacity=capacity,
            now=datetime.now(UTC),
            revoke=_no_revoke,
            per_workspace=0,
            per_person=0,
            pool_pick=None,
        )
        await session.commit()
        return found.machine, found.workspace


async def claim(factory, owner_id, capacity=2):
    machine, _workspace = await claim_both(factory, owner_id, capacity)
    return machine


async def claimed_change(factory, owner_id, tenant_id=TENANT_ZERO_ID):
    """What a claim of the owner's machine, in `tenant_id`, says it changed."""
    with tenant_scope(tenant_id):
        async with factory() as session:
            await lock_claims(session)
            found = await CloudMachineStore().claim(
                session,
                factory,
                owner_id=owner_id,
                capacity=2,
                now=datetime.now(UTC),
                revoke=_no_revoke,
                per_workspace=0,
                per_person=0,
                pool_pick=None,
            )
            await session.commit()
            return found.change


async def claim_in(factory, tenant_id, owner_id, capacity=2):
    with tenant_scope(tenant_id):
        return await claim_both(factory, owner_id, capacity)


async def seed(factory, **fields):
    async with factory() as session:
        machine = await seed_machine(session, **fields)
        await session.commit()
        return machine


async def test_a_claim_says_what_it_changed(factory):
    """The first of these that applies, which `cloud_machine_requested`
    reports; nothing for a machine already running here."""
    assert await claimed_change(factory, "owner-a") == "new"
    assert await claimed_change(factory, "owner-a") is None
    machine, _ = await claim_both(factory, "owner-a")
    async with factory() as session:
        row = await CloudMachineStore().get(session, machine.id)
        row.desired_state = "stopped"
        row.stop_reason = "owner"
        await session.commit()
    assert await claimed_change(factory, "owner-a") == "restarted"
    # Another workspace gets a box of its own: new there, never a join.
    assert await claimed_change(factory, "owner-a", TENANT_B) == "new"
    assert await claimed_change(factory, "owner-a", TENANT_B) is None
    # A v1 machine still joins a second workspace.
    await seed(
        factory,
        owner_id="owner-b",
        state="ready",
        desired_state="retained",
        stop_reason=None,
        revision=1,
    )
    assert await claimed_change(factory, "owner-b", TENANT_B) == "joined_workspace"
    assert await claimed_change(factory, "owner-b", TENANT_B) is None


@pytest.mark.parametrize(
    ("state", "desired_state", "error_code", "retain_for", "detail"),
    [
        ("error", "running", None, None, MACHINE_NEEDS_ATTENTION),
        (
            "error",
            "running",
            "machine_connect_timeout",
            None,
            MACHINE_NEEDS_ATTENTION,
        ),
        ("error", "running", "machine_needs_attention", None, MACHINE_NEEDS_ADMIN),
        ("error", "deleted", "machine_needs_attention", None, MACHINE_NEEDS_ADMIN),
        (
            "error",
            "retained",
            "machine_needs_attention",
            timedelta(0),
            MACHINE_NEEDS_ADMIN,
        ),
        ("error", "deleted", None, None, MACHINE_BEING_REMOVED),
        ("deleting", "deleted", None, None, MACHINE_BEING_REMOVED),
        ("retained", "deleted", None, None, MACHINE_BEING_REMOVED),
        (
            "error",
            "retained",
            "machine_connect_timeout",
            timedelta(0),
            MACHINE_BEING_REMOVED,
        ),
        ("error", "retained", None, timedelta(days=3), MACHINE_NEEDS_ATTENTION),
    ],
)
async def test_a_machine_that_cannot_take_agents_refuses_the_claim(
    factory, state, desired_state, error_code, retain_for, detail
):
    seeded = await seed(
        factory,
        owner_id="owner-a",
        state=state,
        desired_state=desired_state,
        stop_reason=None,
        revision=2,
    )
    async with factory() as session:
        row = await CloudMachineStore().get(session, seeded.id)
        assert row is not None
        row.error_code = error_code
        if retain_for is not None:
            row.retain_until = datetime.now(UTC) + retain_for
        await session.commit()
    with pytest.raises(CloudMachineConflict) as raised:
        await claim(factory, "owner-a")
    assert str(raised.value) == detail


async def test_concurrent_claims_cannot_exceed_capacity(factory):
    results = await asyncio.gather(
        claim(factory, "owner-a", capacity=1),
        claim(factory, "owner-b", capacity=1),
        return_exceptions=True,
    )
    assert sum(isinstance(value, CloudMachine) for value in results) == 1
    assert sum(isinstance(value, CloudMachineConflict) for value in results) == 1


async def test_reusing_a_retained_machine_still_ready_waits_for_it_to_reconnect(
    factory,
):
    retained = await seed(
        factory,
        owner_id="owner-a",
        state="ready",
        desired_state="retained",
        stop_reason=None,
        revision=3,
    )
    machine = await claim(factory, "owner-a")
    assert (machine.id, machine.state, machine.desired_state, machine.revision) == (
        retained.id,
        "provisioning",
        "running",
        4,
    )
    assert machine_starting(machine)


async def ready_machine(session, owner_id="owner-a"):
    return await seed_machine(
        session,
        owner_id=owner_id,
        state="ready",
        desired_state="running",
        stop_reason=None,
        revision=2,
    )


async def test_release_if_empty_expires_a_machine_whose_controller_never_enrolled(
    factory,
):
    store = CloudMachineStore()
    async with factory() as session:
        machine = await ready_machine(session)
        await session.commit()
    now = datetime.now(UTC)
    assert await store.release_if_empty(
        machine, await workspaces_on(factory, machine.id), retention_days=7, now=now
    )
    assert (machine.desired_state, machine.revision, machine.retain_until) == (
        "retained",
        3,
        now,
    )


async def test_release_if_empty_keeps_the_disk_of_a_machine_that_enrolled(factory):
    store = CloudMachineStore()
    async with factory() as session:
        machine = await ready_machine(session)
        await link_controller(session, machine)
        await session.commit()
    workspaces = await workspaces_on(factory, machine.id)
    assert ever_hosted(workspaces)
    now = datetime.now(UTC)
    assert await store.release_if_empty(machine, workspaces, retention_days=7, now=now)
    assert (machine.desired_state, machine.retain_until) == (
        "retained",
        now + timedelta(days=7),
    )


async def test_joining_from_another_workspace_reuses_the_machine(factory):
    """A v1 machine: a box serves one workspace, so only a v1 machine joins."""
    await seed(
        factory,
        owner_id="owner-a",
        state="queued",
        desired_state="running",
        stop_reason=None,
        revision=1,
    )
    first, here = await claim_both(factory, "owner-a")
    observed = datetime.now(UTC)
    async with factory() as session:
        row = await CloudMachineStore().get(session, first.id)
        row.state = "ready"
        row.running_observed_at = observed
        await session.commit()

    machine, there = await claim_in(factory, TENANT_B, "owner-a")
    assert machine.id == first.id
    assert there.id != here.id
    assert (
        there.tenant_id,
        there.machine_id,
        there.owner_id,
        there.controller_id,
    ) == (TENANT_B, machine.id, "owner-a", None)
    # Joined, it is prepared again with a controller for the new workspace.
    assert (
        machine.state,
        machine.desired_state,
        machine.revision,
        machine.running_observed_at,
    ) == ("provisioning", "running", 2, None)
    assert await tenants_of_cloud_machine(factory, machine.id) == [
        TENANT_ZERO_ID,
        TENANT_B,
    ]
    assert [workspace.id for workspace in await workspaces_on(factory, machine.id)] == [
        here.id,
        there.id,
    ]

    again, same = await claim_in(factory, TENANT_B, "owner-a")
    assert (again.id, same.id, again.revision) == (machine.id, there.id, 2)
    back, home = await claim_both(factory, "owner-a")
    assert (back.id, home.id, back.revision) == (machine.id, here.id, 2)


async def test_a_machine_serves_at_most_eight_workspaces(factory):
    """A v1 machine: a box serves one workspace, so only a v1 machine joins more."""
    machine = await seed(
        factory,
        owner_id="owner-a",
        state="ready",
        desired_state="running",
        stop_reason=None,
        revision=1,
    )
    joined, refused = OTHER_WORKSPACES[:-1], OTHER_WORKSPACES[-1]
    for tenant_id in joined:
        await claim_in(factory, tenant_id, "owner-a")
    assert len(await tenants_of_cloud_machine(factory, machine.id)) == (
        MAX_MACHINE_WORKSPACES
    )
    with pytest.raises(CloudMachineConflict) as raised:
        await claim_in(factory, refused, "owner-a")
    assert str(raised.value) == MACHINE_WORKSPACES_FULL
    assert refused not in await tenants_of_cloud_machine(factory, machine.id)
    # A workspace it already serves still has it.
    again, _workspace = await claim_in(factory, joined[0], "owner-a")
    assert again.id == machine.id


@pytest.mark.parametrize(
    ("desired_state", "stop_reason", "held_desired", "bumped"),
    [
        ("running", None, "stopped", True),
        ("stopped", "idle", "stopped", True),
        ("stopped", "owner", "stopped", True),
        ("retained", None, "retained", False),
    ],
)
async def test_an_administrator_holds_a_machine_stopped(
    factory, desired_state, stop_reason, held_desired, bumped
):
    machine = await seed(
        factory,
        owner_id="owner-a",
        state="ready",
        desired_state=desired_state,
        stop_reason=stop_reason,
        revision=3,
    )
    CloudMachineStore().admin_stop(machine, datetime.now(UTC))
    assert admin_stopped(machine)
    assert not owner_stopped(machine) and not idle_sleeping(machine)
    assert (machine.desired_state, machine.stop_reason) == (held_desired, "admin")
    assert machine.revision == (4 if bumped else 3)


@pytest.mark.parametrize("desired_state", ["stopped", "retained"])
async def test_holding_a_held_machine_again_is_refused(factory, desired_state):
    machine = await seed(
        factory,
        owner_id="owner-a",
        state="stopped",
        desired_state=desired_state,
        stop_reason="admin",
        revision=3,
    )
    with pytest.raises(
        CloudMachineConflict, match="already stopped by an administrator"
    ):
        CloudMachineStore().admin_stop(machine, datetime.now(UTC))
    assert machine.revision == 3


@pytest.mark.parametrize(
    ("state", "desired_state"),
    [("deleting", "deleted"), ("retained", "deleted"), ("deleted", "deleted")],
)
async def test_a_machine_being_deleted_cannot_be_held(factory, state, desired_state):
    machine = await seed(
        factory,
        owner_id="owner-a",
        state=state,
        desired_state=desired_state,
        stop_reason=None,
        revision=3,
    )
    with pytest.raises(CloudMachineConflict, match="being deleted"):
        CloudMachineStore().admin_stop(machine, datetime.now(UTC))
    assert machine.stop_reason is None


async def test_the_hold_comes_before_the_machine_s_error(factory):
    seeded = await seed(
        factory,
        owner_id="owner-a",
        state="error",
        desired_state="stopped",
        stop_reason="admin",
        revision=3,
    )
    seeded.error_code = "machine_needs_attention"
    assert claim_conflict(seeded, datetime.now(UTC)) == MACHINE_STOPPED_BY_ADMIN


async def test_releasing_leaves_the_machine_stopped_for_its_owner(factory):
    machine = await seed(
        factory,
        owner_id="owner-a",
        state="stopped",
        desired_state="stopped",
        stop_reason="admin",
        revision=3,
    )
    CloudMachineStore().admin_release(machine, datetime.now(UTC), move_holds=False)
    assert owner_stopped(machine)
    assert (machine.state, machine.revision) == ("stopped", 3)


async def test_releasing_an_isolated_machine_retries_it(factory):
    """Its error was the isolation the operator undid: the owner is left a
    stopped machine to start, not an error only an administrator can clear."""
    machine = await seed(
        factory,
        owner_id="owner-a",
        state="error",
        desired_state="stopped",
        stop_reason="admin",
        revision=3,
    )
    machine.error = "The cloud machine needs repair."
    machine.error_code = "machine_needs_attention"
    CloudMachineStore().admin_release(machine, datetime.now(UTC), move_holds=False)
    assert owner_stopped(machine)
    assert (machine.state, machine.error, machine.error_code, machine.revision) == (
        "queued",
        None,
        None,
        4,
    )


async def test_releasing_a_retained_machine_leaves_it_retained(factory):
    machine = await seed(
        factory,
        owner_id="owner-a",
        state="retained",
        desired_state="retained",
        stop_reason="admin",
        revision=3,
    )
    CloudMachineStore().admin_release(machine, datetime.now(UTC), move_holds=False)
    assert (machine.desired_state, machine.stop_reason) == ("retained", None)


async def test_releasing_a_machine_a_move_holds_gives_the_move_its_hold_back(
    factory,
):
    machine = await seed(
        factory,
        owner_id="owner-a",
        state="stopped",
        desired_state="stopped",
        stop_reason="admin",
        revision=3,
    )
    CloudMachineStore().admin_release(machine, datetime.now(UTC), move_holds=True)
    assert (machine.desired_state, machine.stop_reason) == ("stopped", "migration")
    assert not owner_stopped(machine)


@pytest.mark.parametrize("stop_reason", ["paused", "turned_off", "migration"])
async def test_an_administrator_s_stop_replaces_a_pause_or_turn_off(
    factory, stop_reason
):
    """The pause and the turn-off are kept on the user and the member, which
    every start and wake path still checks, so the hold can take the box's label."""
    machine = await seed(
        factory,
        owner_id="owner-a",
        state="stopped",
        desired_state="stopped",
        stop_reason=stop_reason,
        revision=3,
    )
    CloudMachineStore().admin_stop(machine, datetime.now(UTC))
    assert (machine.desired_state, machine.stop_reason, machine.revision) == (
        "stopped",
        "admin",
        4,
    )


async def test_a_turned_off_machine_or_member_refuses_claim(factory):
    seeded = await seed(
        factory,
        owner_id="owner-a",
        backend="box",
        state="stopped",
        desired_state="stopped",
        stop_reason="turned_off",
        revision=3,
    )
    assert claim_conflict(seeded, datetime.now(UTC)) == MACHINE_TURNED_OFF
    with pytest.raises(CloudMachineConflict) as refused_start:
        CloudMachineStore().start(seeded, datetime.now(UTC))
    assert str(refused_start.value) == MACHINE_TURNED_OFF
    assert (seeded.desired_state, seeded.stop_reason, seeded.revision) == (
        "stopped",
        "turned_off",
        3,
    )
    with pytest.raises(CloudMachineConflict) as refused:
        await claim(factory, "owner-a")
    assert str(refused.value) == MACHINE_TURNED_OFF
    async with factory() as session:
        row = await CloudMachineStore().get(session, seeded.id)
        assert row is not None
        assert (row.desired_state, row.stop_reason, row.revision) == (
            "stopped",
            "turned_off",
            3,
        )
        # Even with the stop reason cleared to idle, a turned-off member cannot claim.
        row.stop_reason = "idle"
        session.add(
            TenantMember(
                tenant_id=TENANT_ZERO_ID,
                user_id="owner-a",
                role="member",
                hosted_enabled=False,
            )
        )
        await session.commit()
    with pytest.raises(CloudMachineConflict) as refused_member:
        await claim(factory, "owner-a")
    assert str(refused_member.value) == MACHINE_TURNED_OFF
    # Once turned back on, the claim restarts the box.
    async with factory() as session:
        member = await session.get(TenantMember, (TENANT_ZERO_ID, "owner-a"))
        assert member is not None
        member.hosted_enabled = True
        await session.commit()
    restarted = await claim(factory, "owner-a")
    assert (restarted.id, restarted.desired_state, restarted.stop_reason) == (
        seeded.id,
        "running",
        None,
    )

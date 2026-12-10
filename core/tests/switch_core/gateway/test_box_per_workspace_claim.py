"""One box per person per workspace: a box serves the one workspace it was
claimed in (`cloud_machines.tenant_id`), and the person's claim in another
workspace gets that workspace's own box, never a join of the first. Revival
only brings back a workspace's own row. A v1 machine still joins each
workspace, as before. Against Postgres."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentController,
    CloudMachine,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.stores.hosted_machine_store import (
    MACHINE_ACCOUNT_DELETING,
    CloudMachineConflict,
    CloudMachineStore,
    lock_claims,
    workspace_on,
)
from switch_core.db.tenant_lookup import tenants_of_cloud_machine
from switch_core.gateway.cloud_controllers import (
    machine_of_controller,
    wake_controller_machine,
)
from switch_core.management.wake_replay import _machine_of
from switch_core.tenant_context import tenant_scope
from switch_core.visibility.stop_reason_sources import load_reason_signals
from tests.switch_core.hosted_machine_helpers import (
    add_tenant,
    add_workspace,
    link_controller,
    place_managed_agent,
    seed_machine,
)
from tests.switch_core.management.harness import Harness, add_member, build_harness

TENANT_B = "tenant-b"


async def _no_revoke(*_args: object, **_kwargs: object) -> None:
    return None


# The claim's arguments a test leaves alone: no controllers to revoke, no
# per-workspace cap, no warm pool.
CLAIM_DEFAULTS: dict = {
    "revoke": _no_revoke,
    "per_workspace": 0,
    "per_person": 0,
    "pool_pick": None,
}


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Harness:
    return build_harness(session_factory)


async def _claim(
    factory: async_sessionmaker[AsyncSession], owner: User
) -> CloudMachine:
    """The owner's box claimed in the bound workspace."""
    async with factory() as session:
        await lock_claims(session)
        claimed = await CloudMachineStore().claim(
            session,
            factory,
            owner_id=owner.id,
            capacity=5,
            now=datetime.now(UTC),
            **CLAIM_DEFAULTS,
        )
        await session.commit()
        return claimed.machine


async def _member_of(
    factory: async_sessionmaker[AsyncSession], owner: User, tenant_id: str
) -> None:
    async with factory() as session:
        if await session.get(Tenant, tenant_id) is None:
            await add_tenant(session, tenant_id)
            await session.commit()
    with tenant_scope(tenant_id):
        async with factory() as session:
            session.add(
                TenantMember(tenant_id=tenant_id, user_id=owner.id, role="member")
            )
            await session.commit()


async def _leave(
    factory: async_sessionmaker[AsyncSession], owner: User, tenant_id: str
) -> None:
    with tenant_scope(tenant_id):
        async with factory() as session:
            await session.execute(
                delete(TenantMember).where(
                    TenantMember.tenant_id == tenant_id,
                    TenantMember.user_id == owner.id,
                )
            )
            await session.commit()


async def _machine(
    factory: async_sessionmaker[AsyncSession], machine_id: str
) -> CloudMachine:
    async with factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine is not None
        return machine


async def _serves(
    factory: async_sessionmaker[AsyncSession], machine_id: str
) -> list[str]:
    return list(await tenants_of_cloud_machine(factory, machine_id))


async def test_a_second_workspace_gets_a_box_of_its_own(harness: Harness) -> None:
    """Each box serves exactly its own workspace: the first is untouched (no
    new revision, no row in the second), and the second is a new box with
    the second workspace's `tenant_id`. Fails if a box is ever joined."""
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    await _member_of(factory, owner, TENANT_B)
    first = await _claim(factory, owner)
    before = await _machine(factory, first.id)

    with tenant_scope(TENANT_B):
        second = await _claim(factory, owner)

    assert second.id != first.id
    assert (first.tenant_id, second.tenant_id) == (TENANT_ZERO_ID, TENANT_B)
    assert second.backend == "box" and second.owner_id == owner.id
    assert await _serves(factory, first.id) == [TENANT_ZERO_ID]
    assert await _serves(factory, second.id) == [TENANT_B]
    after = await _machine(factory, first.id)
    assert (after.revision, after.state, after.desired_state) == (
        before.revision,
        before.state,
        before.desired_state,
    )
    # Each workspace keeps getting its own one back.
    assert (await _claim(factory, owner)).id == first.id
    with tenant_scope(TENANT_B):
        assert (await _claim(factory, owner)).id == second.id


async def test_several_workspaces_give_one_box_each(harness: Harness) -> None:
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    tenants = [TENANT_B, "tenant-c", "tenant-d"]
    boxes = {TENANT_ZERO_ID: (await _claim(factory, owner)).id}
    for tenant_id in tenants:
        await _member_of(factory, owner, tenant_id)
        with tenant_scope(tenant_id):
            boxes[tenant_id] = (await _claim(factory, owner)).id
    assert len(set(boxes.values())) == 4
    async with factory() as session:
        live = await CloudMachineStore().live_of_owner(session, owner.id)
    assert {m.id: m.tenant_id for m in live} == {v: k for k, v in boxes.items()}
    for tenant_id, machine_id in boxes.items():
        assert await _serves(factory, machine_id) == [tenant_id]


async def test_a_box_from_before_the_rule_serving_two_keeps_its_first(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """A row from before the rule: its `tenant_id` is the first workspace, so
    the first gets it and says so in the logs; the second gets its own box."""
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    await _member_of(factory, owner, TENANT_B)
    box = await _claim(factory, owner)
    with tenant_scope(TENANT_B):
        async with factory() as session:
            machine = await session.get(CloudMachine, box.id)
            assert machine is not None
            await add_workspace(session, machine, created_at=datetime.now(UTC))
            await session.commit()

    here = await _claim(factory, owner)
    with tenant_scope(TENANT_B):
        there = await _claim(factory, owner)

    assert here.id == box.id
    assert there.id != box.id and there.tenant_id == TENANT_B
    assert [r for r in caplog.records if "serving 2 workspaces" in r.getMessage()]


async def test_leaving_the_first_workspace_leaves_its_box_and_the_next_gets_its_own(
    harness: Harness,
) -> None:
    """The claim never hands one workspace's box (and disk) to another, even
    once its owner has left the first: the next workspace gets a new box. What
    happens to the box they left is the leaving's, not the claim's."""
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    await _member_of(factory, owner, TENANT_B)
    box = await _claim(factory, owner)
    await _leave(factory, owner, TENANT_ZERO_ID)

    with tenant_scope(TENANT_B):
        fresh = await _claim(factory, owner)

    assert fresh.id != box.id and fresh.tenant_id == TENANT_B
    assert await _serves(factory, box.id) == [TENANT_ZERO_ID]


async def _cleaned_up(
    factory: async_sessionmaker[AsyncSession], machine_id: str
) -> None:
    async with factory() as session:
        row = await CloudMachineStore().locked(session, machine_id)
        assert row is not None
        row.desired_state = "deleted"
        row.state = "deleted"
        await session.commit()


async def test_a_deleted_box_comes_back_only_in_the_workspace_it_served(
    harness: Harness,
) -> None:
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    await _member_of(factory, owner, TENANT_B)
    box = await _claim(factory, owner)
    await _cleaned_up(factory, box.id)

    # Another workspace: a new box, never this one's disk.
    with tenant_scope(TENANT_B):
        elsewhere = await _claim(factory, owner)
    assert elsewhere.id != box.id
    assert (await _machine(factory, box.id)).state == "deleted"
    # Its own workspace: the same row, brought back, still that workspace's.
    revived = await _claim(factory, owner)
    assert revived.id == box.id
    assert (revived.state, revived.tenant_id) == ("queued", TENANT_ZERO_ID)


async def test_each_workspace_revives_only_its_own_row(harness: Harness) -> None:
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    await _member_of(factory, owner, TENANT_B)
    a = await _claim(factory, owner)
    with tenant_scope(TENANT_B):
        b = await _claim(factory, owner)
    await _cleaned_up(factory, a.id)
    await _cleaned_up(factory, b.id)

    with tenant_scope(TENANT_B):
        assert (await _claim(factory, owner)).id == b.id
    assert (await _claim(factory, owner)).id == a.id


async def test_an_old_row_that_served_several_workspaces_is_never_revived(
    harness: Harness,
) -> None:
    """A row from before boxes had a workspace (no `tenant_id`) that served
    two: its disk would come back alongside the other's, so a claim gets a new
    box instead."""
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    await _member_of(factory, owner, TENANT_B)
    async with factory() as session:
        old = await seed_machine(
            session,
            owner_id=owner.id,
            state="deleted",
            desired_state="deleted",
            stop_reason=None,
            revision=1,
            backend="vm",
        )
        await session.commit()
    with tenant_scope(TENANT_B):
        async with factory() as session:
            row = await session.get(CloudMachine, old.id)
            assert row is not None
            await add_workspace(session, row, created_at=datetime.now(UTC))
            await session.commit()

    fresh = await _claim(factory, owner)

    assert fresh.id != old.id
    assert (await _machine(factory, old.id)).state == "deleted"


async def test_a_person_being_deleted_gets_no_box_in_any_workspace(
    harness: Harness,
) -> None:
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    await _member_of(factory, owner, TENANT_B)
    await _claim(factory, owner)
    async with factory() as session:
        row = await session.get(User, owner.id)
        assert row is not None
        row.hosted_deleting_at = datetime.now(UTC)
        await session.commit()
    for tenant_id in (TENANT_ZERO_ID, TENANT_B):
        with tenant_scope(tenant_id), pytest.raises(CloudMachineConflict) as refused:
            await _claim(factory, owner)
        assert str(refused.value) == MACHINE_ACCOUNT_DELETING


async def test_a_v1_machine_still_joins_a_second_workspace(harness: Harness) -> None:
    """The rule is a box's: a v1 machine runs a controller per workspace."""
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    await _member_of(factory, owner, TENANT_B)
    # No new v1 machine is made any more: the owner already has one.
    async with factory() as session:
        machine = await seed_machine(
            session,
            owner_id=owner.id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
            backend="vm",
        )
        await session.commit()
    async with factory() as session:
        await lock_claims(session)
        first = await CloudMachineStore().claim(
            session,
            factory,
            owner_id=owner.id,
            capacity=5,
            now=datetime.now(UTC),
            **CLAIM_DEFAULTS,
        )
        await session.commit()
    assert first.machine.id == machine.id
    with tenant_scope(TENANT_B):
        async with factory() as session:
            await lock_claims(session)
            joined = await CloudMachineStore().claim(
                session,
                factory,
                owner_id=owner.id,
                capacity=5,
                now=datetime.now(UTC),
                **CLAIM_DEFAULTS,
            )
            await session.commit()
    assert first.machine.backend == "vm"
    assert (joined.machine.id, joined.change) == (first.machine.id, "joined_workspace")


async def _legacy_two_workspace_box(
    factory: async_sessionmaker[AsyncSession], owner: User
) -> tuple[CloudMachine, str, str]:
    """A box from before a box served one workspace: claimed in the first
    (its `tenant_id`), with a second row in tenant-b running a controller
    and one of the owner's agents there. Returns the box, tenant-b's row id
    and its controller id."""
    await _member_of(factory, owner, TENANT_B)
    box = await _claim(factory, owner)
    with tenant_scope(TENANT_B):
        async with factory() as session:
            machine = await session.get(CloudMachine, box.id)
            assert machine is not None
            row = await add_workspace(session, machine, created_at=datetime.now(UTC))
            # Linked by hand: `workspace_on` no longer shows tenant-b's row on
            # a box that isn't tenant-b's.
            controller = AgentController(
                owner_id=owner.id, name="Switch Cloud", kind="ec2"
            )
            session.add(controller)
            await session.flush()
            row.controller_id = controller.id
            await place_managed_agent(
                session, owner_id=owner.id, controller_id=controller.id, name="b-agent"
            )
            await session.commit()
            return box, row.id, controller.id


async def test_a_new_box_takes_over_the_workspace_row_left_on_an_older_box(
    harness: Harness,
) -> None:
    """tenant-b's row on the older box moves to tenant-b's new box, its
    controller revoked at once, so nothing of tenant-b runs on the first
    workspace's box any more; the new box's controller, enrolling in its
    place, moves the owner's tenant-b agents across."""
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    box, row_id, controller_id = await _legacy_two_workspace_box(factory, owner)
    revoked: list[tuple[str, str]] = []

    async def record(_session, tenant_id: str, controller: str) -> None:
        revoked.append((tenant_id, controller))

    with tenant_scope(TENANT_B):
        async with factory() as session:
            await lock_claims(session)
            claimed = await CloudMachineStore().claim(
                session,
                factory,
                owner_id=owner.id,
                capacity=5,
                now=datetime.now(UTC),
                revoke=record,
                per_workspace=0,
                per_person=0,
                pool_pick=None,
            )
            await session.commit()

    assert claimed.machine.id != box.id and claimed.machine.tenant_id == TENANT_B
    assert claimed.workspace.id == row_id  # the same row, moved
    assert claimed.workspace.controller_id == controller_id  # replaced at enrolment
    assert revoked == [(TENANT_B, controller_id)]
    assert await _serves(factory, box.id) == [TENANT_ZERO_ID]
    assert await _serves(factory, claimed.machine.id) == [TENANT_B]


async def test_a_new_box_with_nothing_to_take_over_gets_a_fresh_row(
    harness: Harness,
) -> None:
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    await _member_of(factory, owner, TENANT_B)
    await _claim(factory, owner)
    with tenant_scope(TENANT_B):
        fresh = await _claim(factory, owner)
        async with factory() as session:
            row = await workspace_on(session, fresh.id)
    assert row is not None and row.controller_id is None


async def test_another_workspaces_row_on_a_box_reaches_nothing(
    harness: Harness,
) -> None:
    """Security's fence: a box serves its own workspace only. tenant-b's row
    on the first workspace's box (from before the rule) finds no machine, so
    a message or a placement in tenant-b never wakes it, and its reports go
    nowhere."""
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    box, _row_id, controller_id = await _legacy_two_workspace_box(factory, owner)
    async with factory() as session:
        row = await CloudMachineStore().locked(session, box.id)
        assert row is not None
        row.desired_state, row.stop_reason = "stopped", "idle"  # asleep
        await session.commit()

    with tenant_scope(TENANT_B):
        async with factory() as session:
            assert await machine_of_controller(session, controller_id) is None
            for trigger in ("message", "agent_placed"):
                woken = await wake_controller_machine(
                    session,
                    controller_id,
                    datetime.now(UTC),
                    trigger,  # type: ignore[arg-type]
                )
                assert woken is None
            await session.commit()
    assert (await _machine(factory, box.id)).desired_state == "stopped"


async def test_a_box_never_wakes_for_a_workspace_its_owner_left(
    harness: Harness,
) -> None:
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    await _member_of(factory, owner, TENANT_B)
    with tenant_scope(TENANT_B):
        box = await _claim(factory, owner)
        async with factory() as session:
            machine = await CloudMachineStore().locked(session, box.id)
            assert machine is not None
            controller_id = (await link_controller(session, machine)).id
            machine.desired_state, machine.stop_reason = "stopped", "idle"
            await session.commit()
        async with factory() as session:
            await wake_controller_machine(
                session, controller_id, datetime.now(UTC), "message"
            )
            await session.commit()
    assert (await _machine(factory, box.id)).desired_state == "running"
    with tenant_scope(TENANT_B):
        async with factory() as session:
            machine = await CloudMachineStore().locked(session, box.id)
            assert machine is not None
            machine.desired_state, machine.stop_reason = "stopped", "idle"
            await session.commit()
    await _leave(factory, owner, TENANT_B)
    with tenant_scope(TENANT_B):
        async with factory() as session:
            await wake_controller_machine(
                session, controller_id, datetime.now(UTC), "message"
            )
            await session.commit()
    assert (await _machine(factory, box.id)).desired_state == "stopped"


async def test_an_owned_box_with_no_workspace_is_never_revived_into_another(
    harness: Harness,
) -> None:
    """Security's point 2: a cleaned-up box with no `tenant_id` comes back only
    where its one row is; claimed anywhere else, it stays deleted and a new
    box is made."""
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    await _member_of(factory, owner, TENANT_B)
    with tenant_scope(TENANT_B):
        async with factory() as session:
            old = await seed_machine(
                session,
                owner_id=owner.id,
                state="deleted",
                desired_state="deleted",
                stop_reason=None,
                revision=1,
                backend="box",
            )
            old.tenant_id = None
            await session.commit()

    fresh = await _claim(factory, owner)
    assert fresh.id != old.id
    assert (await _machine(factory, old.id)).state == "deleted"
    with tenant_scope(TENANT_B):
        assert (await _claim(factory, owner)).id == old.id  # its own workspace
    assert (await _machine(factory, old.id)).tenant_id == TENANT_B


async def test_the_other_controller_lookups_ignore_another_workspaces_row(
    harness: Harness,
) -> None:
    """The lookups that find a machine by controller id, not through
    `workspace_on`: the wake replay and the stop-reason signals. tenant-b's
    controller on the first workspace's box finds no machine in either."""
    factory = harness.session_factory
    owner = await add_member(factory, "ada")
    box, _row_id, controller_id = await _legacy_two_workspace_box(factory, owner)
    with tenant_scope(TENANT_B):
        async with factory() as session:
            assert await _machine_of(session, TENANT_B, controller_id) is None
            signals = await load_reason_signals(
                session,
                TENANT_B,
                agent_ids=["any-agent"],
                controller_ids=[controller_id],
            )
            assert signals.boxes == {}
    # Its own workspace still finds it, through its own row.
    async with factory() as session:
        row = await workspace_on(session, box.id)
        assert row is not None

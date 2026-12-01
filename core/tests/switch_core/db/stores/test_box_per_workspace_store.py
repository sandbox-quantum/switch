"""A box serves one workspace, and a person has at most one live box in each:
the store's lookups and the database's unique rule."""

import pytest
from sqlalchemy.exc import IntegrityError

from switch_core.db.models import TENANT_ZERO_ID, User
from switch_core.db.stores.hosted_machine_store import CloudMachineStore
from switch_core.tenant_context import tenant_scope
from tests.switch_core.hosted_machine_helpers import add_tenant, seed_machine

TENANT_B = "tenant-b"


@pytest.fixture
async def factory(session_factory):
    async with session_factory() as session:
        for owner in ("owner-a", "owner-b"):
            session.add(
                User(
                    id=owner,
                    name=owner,
                    email=f"{owner}@example.com",
                    role="user",
                    password_hash="unused",
                )
            )
        await add_tenant(session, TENANT_B)
        await session.commit()
    return session_factory


async def _box(factory, owner_id, tenant_id, *, state="ready", backend="box"):
    with tenant_scope(tenant_id):
        async with factory() as session:
            machine = await seed_machine(
                session,
                owner_id=owner_id,
                state=state,
                desired_state="running",
                stop_reason=None,
                revision=1,
                backend=backend,
            )
            await session.commit()
            return machine.id


async def test_a_person_s_box_in_each_workspace_is_found_by_that_workspace(factory):
    zero = await _box(factory, "owner-a", TENANT_ZERO_ID)
    b = await _box(factory, "owner-a", TENANT_B)
    other = await _box(factory, "owner-b", TENANT_B)
    store = CloudMachineStore()
    async with factory() as session:
        assert (await store.live_for(session, "owner-a", TENANT_ZERO_ID)).id == zero
        assert (await store.live_for(session, "owner-a", TENANT_B)).id == b
        assert (await store.live_for(session, "owner-b", TENANT_B)).id == other
        assert await store.live_for(session, "owner-b", TENANT_ZERO_ID) is None
        assert [m.id for m in await store.live_of_owner(session, "owner-a")] == [
            zero,
            b,
        ]


async def test_a_deleted_box_is_not_live_and_frees_its_workspace(factory):
    await _box(factory, "owner-a", TENANT_B, state="deleted")
    async with factory() as session:
        assert await CloudMachineStore().live_for(session, "owner-a", TENANT_B) is None
    again = await _box(factory, "owner-a", TENANT_B)
    async with factory() as session:
        assert (
            await CloudMachineStore().live_for(session, "owner-a", TENANT_B)
        ).id == again


async def test_two_live_boxes_for_one_person_in_one_workspace_are_refused(factory):
    await _box(factory, "owner-a", TENANT_B)
    with pytest.raises(IntegrityError):
        await _box(factory, "owner-a", TENANT_B)


async def test_a_v1_machine_serves_every_workspace_and_stays_one_per_person(factory):
    vm = await _box(factory, "owner-a", TENANT_ZERO_ID, backend="vm")
    async with factory() as session:
        store = CloudMachineStore()
        assert (await store.live_for(session, "owner-a", TENANT_ZERO_ID)).id == vm
        assert (await store.live_for(session, "owner-a", TENANT_B)).id == vm
        machine = await store.get(session, vm)
        assert machine.tenant_id is None
    with pytest.raises(IntegrityError):
        await _box(factory, "owner-a", TENANT_B, backend="vm")


async def test_another_workspace_s_row_left_on_a_box_is_not_served(factory):
    """An older box that served two workspaces keeps the second's row; the
    box serves only its own workspace, so the second finds nothing, while a
    teardown still sees every row."""
    from datetime import UTC, datetime

    from switch_core.db.stores.hosted_machine_store import (
        workspace_on,
        workspaces_on,
    )
    from tests.switch_core.hosted_machine_helpers import add_workspace

    box = await _box(factory, "owner-a", TENANT_ZERO_ID)
    with tenant_scope(TENANT_B):
        async with factory() as session:
            machine = await CloudMachineStore().get(session, box)
            await add_workspace(session, machine, created_at=datetime.now(UTC))
            await session.commit()
        async with factory() as session:
            assert await workspace_on(session, box) is None
    with tenant_scope(TENANT_ZERO_ID):
        async with factory() as session:
            assert await workspace_on(session, box) is not None
    assert [w.tenant_id for w in await workspaces_on(factory, box)] == [TENANT_ZERO_ID]
    assert sorted(
        w.tenant_id for w in await workspaces_on(factory, box, every_row=True)
    ) == sorted([TENANT_ZERO_ID, TENANT_B])


async def test_another_workspace_s_controller_never_reaches_a_box(factory):
    """B's controller, enrolled on a row left on a box whose workspace is A,
    finds no machine: a message in B can't wake A's box. A's own controller
    still finds it."""
    from datetime import UTC, datetime

    from switch_core.db.models import AgentController
    from switch_core.gateway.cloud_controllers import machine_of_controller
    from tests.switch_core.hosted_machine_helpers import (
        add_workspace,
        link_controller,
    )

    box = await _box(factory, "owner-a", TENANT_ZERO_ID)
    with tenant_scope(TENANT_ZERO_ID):
        async with factory() as session:
            own = await link_controller(
                session, await CloudMachineStore().get(session, box)
            )
            await session.commit()
            own_id = own.id
        async with factory() as session:
            found = await machine_of_controller(session, own_id)
            assert found is not None and found[0].id == box
    with tenant_scope(TENANT_B):
        async with factory() as session:
            machine = await CloudMachineStore().get(session, box)
            row = await add_workspace(session, machine, created_at=datetime.now(UTC))
            stray = AgentController(owner_id="owner-a", name="Switch Cloud", kind="ec2")
            session.add(stray)
            await session.flush()
            row.controller_id = stray.id
            await session.commit()
            stray_id = stray.id
        async with factory() as session:
            assert await machine_of_controller(session, stray_id) is None

"""What Core did about a box's pending image update (`box_update_records`):
read back, the owner told once however many processes try, each stop
recorded with its wake owed, and the record gone with its machine. Against Postgres, on
sessions bound to no workspace, as the update sweep runs."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from switch_core.db.models import BoxUpdateRecord as Row
from switch_core.db.models import CloudMachine, User
from switch_core.db.stores.box_update_store import (
    owed_wakes,
    record_notified,
    record_stopped,
    record_woken,
    update_record,
)
from switch_core.tenant_context import no_tenant
from tests.switch_core.hosted_machine_helpers import seed_machine

pytestmark = pytest.mark.no_ambient_tenant

NOW = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
IMAGE = "registry.example/switch/box@sha256:" + "a" * 64
NEXT = "registry.example/switch/box@sha256:" + "b" * 64


@pytest.fixture
async def machine_id(session_factory) -> str:  # type: ignore[no-untyped-def]
    from switch_core.db.models import TENANT_ZERO_ID
    from switch_core.tenant_context import tenant_scope

    with no_tenant():
        async with session_factory() as session:
            session.add(
                User(
                    id="owner-u",
                    name="u",
                    email="u@example.com",
                    role="user",
                    password_hash="unused",
                )
            )
            await session.commit()
    with tenant_scope(TENANT_ZERO_ID):
        async with session_factory() as session:
            machine = await seed_machine(
                session,
                owner_id="owner-u",
                state="ready",
                desired_state="running",
                stop_reason=None,
                revision=1,
                backend="box",
            )
            await session.commit()
            return machine.id


async def test_nothing_is_recorded_until_the_owner_is_told(
    session_factory, machine_id
) -> None:  # type: ignore[no-untyped-def]
    with no_tenant():
        async with session_factory() as session:
            assert await update_record(session, machine_id, IMAGE) is None
            assert await record_notified(
                session, machine_id, IMAGE, "critical", NOW + timedelta(hours=1), NOW
            )
            await session.commit()
        async with session_factory() as session:
            record = await update_record(session, machine_id, IMAGE)
    assert record is not None
    assert (record.severity, record.notified_at, record.stop_at, record.stopped_at) == (
        "critical",
        NOW,
        NOW + timedelta(hours=1),
        None,
    )


async def test_the_owner_is_told_once_however_many_processes_try(
    session_factory, machine_id
) -> None:  # type: ignore[no-untyped-def]
    async def one(at: datetime) -> bool:
        with no_tenant():
            async with session_factory() as session:
                told = await record_notified(
                    session, machine_id, IMAGE, "critical", at + timedelta(hours=1), at
                )
                await session.commit()
                return told

    answers = await asyncio.gather(*(one(NOW + timedelta(seconds=i)) for i in range(5)))
    assert sorted(answers) == [False, False, False, False, True]
    with no_tenant():
        async with session_factory() as session:
            rows = list(
                await session.scalars(select(Row).where(Row.machine_id == machine_id))
            )
    assert len(rows) == 1


async def test_each_new_image_is_its_own_update(session_factory, machine_id) -> None:  # type: ignore[no-untyped-def]
    with no_tenant():
        async with session_factory() as session:
            assert await record_notified(
                session, machine_id, IMAGE, "critical", NOW, NOW
            )
            assert await record_notified(session, machine_id, NEXT, "high", NOW, NOW)
            await session.commit()
            assert (await update_record(session, machine_id, NEXT)).severity == "high"  # type: ignore[union-attr]


async def test_the_latest_stop_owes_a_wake_until_it_is_woken(
    session_factory, machine_id
) -> None:  # type: ignore[no-untyped-def]
    later = NOW + timedelta(hours=2)
    with no_tenant():
        async with session_factory() as session:
            await record_stopped(session, machine_id, IMAGE, "low", NOW)
            await session.commit()
            record = await update_record(session, machine_id, IMAGE)
            assert record is not None
            assert (record.notified_at, record.stopped_at, record.woken_at) == (
                None,
                NOW,
                None,
            )
            assert await owed_wakes(session, IMAGE) == [machine_id]
            assert await owed_wakes(session, NEXT) == []
            await record_woken(session, machine_id, IMAGE, NOW + timedelta(minutes=3))
            await session.commit()
            assert await owed_wakes(session, IMAGE) == []
            # Stopped again (a message woke it on the old image): owed again.
            await record_stopped(session, machine_id, IMAGE, "low", later)
            await session.commit()
            record = await update_record(session, machine_id, IMAGE)
    assert record is not None
    assert (record.stopped_at, record.woken_at) == (later, None)


async def test_a_box_stopped_while_quiet_can_still_be_told_of_the_deadline(
    session_factory, machine_id
) -> None:  # type: ignore[no-untyped-def]
    with no_tenant():
        async with session_factory() as session:
            await record_stopped(session, machine_id, IMAGE, "high", NOW)
            assert await record_notified(
                session, machine_id, IMAGE, "high", NOW + timedelta(hours=4), NOW
            )
            assert not await record_notified(
                session, machine_id, IMAGE, "high", NOW + timedelta(hours=4), NOW
            )
            await session.commit()
            record = await update_record(session, machine_id, IMAGE)
    assert record is not None
    assert (record.notified_at, record.stop_at, record.stopped_at) == (
        NOW,
        NOW + timedelta(hours=4),
        NOW,
    )


async def test_an_unknown_severity_is_refused(session_factory, machine_id) -> None:  # type: ignore[no-untyped-def]
    with no_tenant():
        async with session_factory() as session:
            with pytest.raises(ValueError):
                await record_notified(session, machine_id, IMAGE, "urgent", NOW, NOW)
            with pytest.raises(ValueError):
                await record_stopped(session, machine_id, IMAGE, "medium", NOW)


async def test_the_record_goes_with_its_machine(session_factory, machine_id) -> None:  # type: ignore[no-untyped-def]
    from switch_core.db.models import TENANT_ZERO_ID, MachineWorkspace
    from switch_core.tenant_context import tenant_scope

    with no_tenant():
        async with session_factory() as session:
            await record_notified(session, machine_id, IMAGE, "critical", NOW, NOW)
            await session.commit()
    # As the machine's removal does: its workspace row first, then the machine.
    with tenant_scope(TENANT_ZERO_ID):
        async with session_factory() as session:
            await session.execute(
                delete(MachineWorkspace).where(
                    MachineWorkspace.machine_id == machine_id
                )
            )
            await session.commit()
    with no_tenant():
        async with session_factory() as session:
            await session.execute(
                delete(CloudMachine).where(CloudMachine.id == machine_id)
            )
            await session.commit()
        async with session_factory() as session:
            assert await update_record(session, machine_id, IMAGE) is None


async def test_a_lagging_core_never_takes_a_box_s_generation_back(
    session_factory, machine_id
) -> None:  # type: ignore[no-untyped-def]
    """Two Core processes across a resume: one has written generation 1; the other, still on 0, mustn't wipe it."""
    from switch_core.db.stores.box_update_store import record_movable, record_notified

    async with session_factory() as session:
        first = await record_movable(
            session, machine_id, IMAGE, "low", NOW, generation=1
        )
        await record_notified(session, machine_id, IMAGE, "low", NOW, NOW, generation=1)
        await session.commit()
    later = NOW + timedelta(minutes=1)
    async with session_factory() as session:
        lagging = await record_movable(
            session, machine_id, IMAGE, "low", later, generation=0
        )
        told = await record_notified(
            session, machine_id, IMAGE, "low", later, later, generation=0
        )
        await session.commit()
    assert lagging == first == NOW and not told
    async with session_factory() as session:
        record = await update_record(session, machine_id, IMAGE, generation=1)
    assert record is not None and record.movable_at == NOW and record.notified_at == NOW


async def test_the_operator_s_generation_never_goes_back_for_its_target(
    session_factory,
) -> None:  # type: ignore[no-untyped-def]
    from switch_core.db.stores.hosted_pool_store import (
        operator,
        record_operator,
        record_rollout_generation,
    )

    async with session_factory() as session:
        await record_operator(session, template_revision=None, capabilities=[], now=NOW)
        await record_rollout_generation(session, "b" * 12, 2)
        await record_rollout_generation(session, "b" * 12, 1)
        await session.commit()
        row = await operator(session)
    assert row is not None and row.rollout_generation == 2

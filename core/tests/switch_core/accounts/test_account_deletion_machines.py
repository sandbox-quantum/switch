"""Deleting an account tears its cloud machines down first, through the
purge's per-account teardown the test-account reset uses too.

Against Postgres. A box goes as the box side takes it: wanted deleted, the
box scaler's `stopped` (`box_deleted`), then the provisioner's removal claim
and its confirmation the disk is gone. A v1 machine goes when its controller
reports it deleted. Until then the deletion waits, having deleted nothing
else, and holds off any claim for the account.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.accounts.account_reset import AccountReset
from switch_core.accounts.deletion import (
    MACHINES_WAITING,
    AccountDeletionRefused,
    AccountDeletionWaiting,
    Workspace,
)
from switch_core.accounts.organization_purge import PurgeRefused
from switch_core.db.audit import ServerAuditAction
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentControllerEnrollmentCode,
    CloudMachine,
    HostedMigration,
    MachineWorkspace,
    ServerAuditEvent,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.hosted_machine_store import (
    CloudMachineStore,
    box_deleted,
    lock_claims,
)
from switch_core.visibility.box_removal import (
    claim_removal,
    record_removal_gone,
    removal_state,
    stuck_removals,
)
from tests.switch_core.accounts.test_account_deletion import _deletion
from tests.switch_core.gateway.test_reset_test_account import _solo_workspace
from tests.switch_core.hosted_machine_helpers import add_workspace, seed_machine

ZERO = Workspace(id=TENANT_ZERO_ID, name="Zero", role="member")


async def _person(session_factory: async_sessionmaker[AsyncSession]) -> User:
    async with session_factory() as session:
        user = User(
            name="leaving",
            email=f"leaving-{uuid.uuid4().hex[:6]}@example.test",
            role="user",
        )
        session.add(user)
        await session.flush()
        session.add(
            TenantMember(tenant_id=TENANT_ZERO_ID, user_id=user.id, role="member")
        )
        await session.commit()
        return user


async def _workspace(
    session_factory: async_sessionmaker[AsyncSession], user: User | None
) -> Workspace:
    """Another workspace, with `user` in it as a member, or nobody."""
    tenant_id = f"ws-{uuid.uuid4().hex[:6]}"
    async with session_factory() as session:
        session.add(Tenant(id=tenant_id, slug=tenant_id, name="Other"))
        await session.flush()
        if user is not None:
            session.add(
                TenantMember(tenant_id=tenant_id, user_id=user.id, role="member")
            )
        await session.commit()
    return Workspace(id=tenant_id, name="Other", role="member")


async def _machine(
    session_factory: async_sessionmaker[AsyncSession],
    user: User,
    backend: str,
    also_serves: list[str] = [],  # noqa: B006
) -> str:
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        machine = await seed_machine(
            session,
            owner_id=user.id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
            backend=backend,
        )
        await session.commit()
        machine_id = machine.id
    for tenant_id in also_serves:
        async with tenant_session(session_factory, tenant_id) as session:
            row = await session.get(CloudMachine, machine_id)
            assert row is not None
            await add_workspace(session, row, created_at=datetime.now(UTC))
            await session.commit()
    return machine_id


async def _scaler_stops(session_factory, machine_id: str) -> None:
    async with session_factory() as session:
        machine = await CloudMachineStore().locked(session, machine_id)
        assert machine is not None and machine.desired_state == "deleted"
        await box_deleted(session, machine, datetime.now(UTC))
        await session.commit()


async def _removal_runs(session_factory, machine_id: str) -> None:
    async with session_factory() as session:
        claimed = await claim_removal(session, datetime.now(UTC))
        assert claimed is not None and claimed.machine_id == machine_id
        await session.commit()
    async with session_factory() as session:
        assert await record_removal_gone(
            session, machine_id, claimed.claim_token, datetime.now(UTC)
        )
        await session.commit()


async def _delete(session_factory, deletion, user: User, workspaces: list[Workspace]):
    async with session_factory() as session:
        fresh = await session.get(User, user.id)
        assert fresh is not None
        assert await deletion.refusal(session, fresh, workspaces) is None
        await session.commit()
        return await deletion.delete(session, fresh, workspaces, actor_id=user.id)


async def _exists(session_factory, model, key) -> bool:
    async with session_factory() as session:
        return await session.get(model, key) is not None


async def _deleting(session_factory, user_id: str) -> bool:
    async with session_factory() as session:
        return (
            await session.scalar(
                select(User.hosted_deleting_at).where(User.id == user_id)
            )
            is not None
        )


async def test_a_box_goes_disk_and_all_before_the_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    machine_id = await _machine(session_factory, user, "box")

    with pytest.raises(AccountDeletionWaiting) as waiting:
        await _delete(session_factory, deletion, user, [ZERO])
    assert str(waiting.value) == MACHINES_WAITING
    assert machine_id not in str(waiting.value)
    assert any(machine_id in line for line in waiting.value.waiting)
    assert await _exists(session_factory, User, user.id)
    assert await _deleting(session_factory, user.id)

    await _scaler_stops(session_factory, machine_id)
    # Deleted, but its disk not yet removed: still waiting, account kept.
    with pytest.raises(AccountDeletionWaiting):
        await _delete(session_factory, deletion, user, [ZERO])
    assert await _exists(session_factory, User, user.id)
    assert await _exists(session_factory, CloudMachine, machine_id)

    await _removal_runs(session_factory, machine_id)
    await _delete(session_factory, deletion, user, [ZERO])
    assert not await _exists(session_factory, User, user.id)
    assert not await _exists(session_factory, CloudMachine, machine_id)
    async with session_factory() as session:
        assert await removal_state(session, machine_id) == "gone"
        teardowns = list(
            await session.scalars(
                select(ServerAuditEvent).where(
                    ServerAuditEvent.action == ServerAuditAction.USER_MACHINES_TEARDOWN,
                    ServerAuditEvent.target_id == user.id,
                )
            )
        )
    # Once, whatever the number of asks; who asked.
    assert len(teardowns) == 1
    assert teardowns[0].actor_user_id == user.id
    assert teardowns[0].details["requested_by"] == "self"
    assert teardowns[0].details["for"] == "deletion"


async def test_a_removal_an_account_deletion_waits_on_alerts_after_a_lease(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A person waits on their deletion while their box's removal is stuck:
    it counts as stuck after 15 minutes, where a box nobody waits on counts
    after an hour."""
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    machine_id = await _machine(session_factory, user, "box")
    with pytest.raises(AccountDeletionWaiting):
        await _delete(session_factory, deletion, user, [ZERO])
    await _scaler_stops(session_factory, machine_id)
    # Another person's box, deleted without their account going.
    other = await _machine(session_factory, await _person(session_factory), "box")
    async with session_factory() as session:
        row = await CloudMachineStore().locked(session, other)
        assert row is not None
        row.desired_state = "deleted"
        await session.commit()
    await _scaler_stops(session_factory, other)

    now = datetime.now(UTC)
    async with session_factory() as session:
        assert await stuck_removals(session, now + timedelta(minutes=14)) == []
        assert await stuck_removals(session, now + timedelta(minutes=16)) == [
            machine_id
        ]
        assert sorted(
            await stuck_removals(session, now + timedelta(minutes=61))
        ) == sorted([machine_id, other])

    await _removal_runs(session_factory, machine_id)
    async with session_factory() as session:
        assert await stuck_removals(session, now + timedelta(minutes=16)) == []


async def test_a_v1_machine_goes_once_its_controller_reports_it_deleted(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    machine_id = await _machine(session_factory, user, "vm")

    with pytest.raises(AccountDeletionWaiting):
        await _delete(session_factory, deletion, user, [ZERO])
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine is not None and machine.desired_state == "deleted"
        assert machine.expedite_deletion
        # The v1 controller terminates it, disk included, then reports it.
        machine.state = "deleted"
        await session.commit()
    await _delete(session_factory, deletion, user, [ZERO])
    assert not await _exists(session_factory, User, user.id)
    async with session_factory() as session:
        # No box removal is ever named for a v1 machine.
        assert await removal_state(session, machine_id) == "none"


async def test_no_machine_deletes_as_before(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    await _delete(session_factory, deletion, user, [ZERO])
    assert not await _exists(session_factory, User, user.id)


@pytest.mark.parametrize("step", ["freezing", "frozen", "flipped", "held", "copied"])
async def test_a_move_under_way_is_refused_with_nothing_changed(
    session_factory: async_sessionmaker[AsyncSession], step: str
) -> None:
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    machine_id = await _machine(session_factory, user, "vm")
    now = datetime.now(UTC)
    async with session_factory() as session:
        session.add(
            HostedMigration(
                owner_id=user.id,
                machine_id=machine_id,
                step=step,
                started_at=now,
                updated_at=now,
            )
        )
        await session.commit()
        fresh = await session.get(User, user.id)
        assert fresh is not None
        reason = await deletion.refusal(session, fresh, [ZERO])
    assert reason is not None and f"step {step}" in reason
    assert user.email not in reason
    with pytest.raises(AccountDeletionRefused) as refused:
        async with session_factory() as session:
            fresh = await session.get(User, user.id)
            assert fresh is not None
            await deletion.delete(session, fresh, [ZERO], actor_id=user.id)
    assert not isinstance(refused.value, AccountDeletionWaiting)
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine is not None and machine.desired_state == "running"
    assert not await _deleting(session_factory, user.id)


async def test_a_finished_move_no_longer_blocks_the_deletion(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A move's row held the machine row the deletion removes; it's handed
    over and goes first."""
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    machine_id = await _machine(session_factory, user, "box")
    now = datetime.now(UTC)
    async with session_factory() as session:
        session.add(
            HostedMigration(
                owner_id=user.id,
                machine_id=machine_id,
                step="done",
                v1_instance_id="i-0123456789abcdef0",
                started_at=now,
                updated_at=now,
                done_at=now,
            )
        )
        await session.commit()
    with pytest.raises(AccountDeletionWaiting):
        await _delete(session_factory, deletion, user, [ZERO])
    await _scaler_stops(session_factory, machine_id)
    await _removal_runs(session_factory, machine_id)
    await _delete(session_factory, deletion, user, [ZERO])
    assert not await _exists(session_factory, User, user.id)
    assert not await _exists(session_factory, HostedMigration, user.id)


async def test_a_box_shared_into_the_persons_workspaces_goes_entirely(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    other = await _workspace(session_factory, user)
    machine_id = await _machine(session_factory, user, "box", also_serves=[other.id])

    with pytest.raises(AccountDeletionWaiting):
        await _delete(session_factory, deletion, user, [ZERO, other])
    await _scaler_stops(session_factory, machine_id)
    await _removal_runs(session_factory, machine_id)
    await _delete(session_factory, deletion, user, [ZERO, other])
    assert not await _exists(session_factory, User, user.id)
    assert not await _exists(session_factory, CloudMachine, machine_id)
    async with session_factory() as session:
        left = await session.scalar(
            select(MachineWorkspace.id).where(MachineWorkspace.machine_id == machine_id)
        )
    assert left is None


async def test_a_box_whose_workspace_the_person_isnt_in_goes_with_the_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A box serves its one workspace (`tenant_id`) and is its owner's alone.
    One left in a workspace the person is no longer in refuses nothing and is
    torn down with the account."""
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    theirs = await _workspace(session_factory, None)
    machine_id = await _box_in(session_factory, user, theirs.id)

    async with session_factory() as session:
        fresh = await session.get(User, user.id)
        assert fresh is not None
        assert await deletion.refusal(session, fresh, [ZERO]) is None
    with pytest.raises(AccountDeletionWaiting):
        await _delete(session_factory, deletion, user, [ZERO])
    await _scaler_stops(session_factory, machine_id)
    await _removal_runs(session_factory, machine_id)
    await _delete(session_factory, deletion, user, [ZERO])
    assert not await _exists(session_factory, User, user.id)
    assert not await _exists(session_factory, CloudMachine, machine_id)
    assert await _exists(session_factory, Tenant, theirs.id)


async def test_a_leftover_workspace_row_doesnt_block_the_box_going(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A box from before a box per workspace may still have a second
    workspace's row: it doesn't count as a workspace the box serves, so it
    doesn't refuse the deletion, and goes with the box."""
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    theirs = await _workspace(session_factory, None)
    machine_id = await _machine(session_factory, user, "box", also_serves=[theirs.id])

    async with session_factory() as session:
        fresh = await session.get(User, user.id)
        assert fresh is not None
        assert await deletion.refusal(session, fresh, [ZERO]) is None
    with pytest.raises(AccountDeletionWaiting):
        await _delete(session_factory, deletion, user, [ZERO])
    await _scaler_stops(session_factory, machine_id)
    await _removal_runs(session_factory, machine_id)
    await _delete(session_factory, deletion, user, [ZERO])
    assert not await _exists(session_factory, User, user.id)
    assert not await _exists(session_factory, CloudMachine, machine_id)


async def test_an_unused_enrollment_code_doesnt_block_the_deletion(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The one-time code a box was issued before its controller enrolled
    names the box's workspace row: it goes before that row does."""
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    machine_id = await _machine(session_factory, user, "box")
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        workspace_id = await session.scalar(
            select(MachineWorkspace.id).where(MachineWorkspace.machine_id == machine_id)
        )
        assert workspace_id is not None
        code = AgentControllerEnrollmentCode(
            owner_id=user.id,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            machine_workspace_id=workspace_id,
        )
        session.add(code)
        await session.commit()
        code_id = code.id

    with pytest.raises(AccountDeletionWaiting):
        await _delete(session_factory, deletion, user, [ZERO])
    await _scaler_stops(session_factory, machine_id)
    await _removal_runs(session_factory, machine_id)
    await _delete(session_factory, deletion, user, [ZERO])
    assert not await _exists(session_factory, User, user.id)
    assert not await _exists(session_factory, AgentControllerEnrollmentCode, code_id)
    assert not await _exists(
        session_factory, MachineWorkspace, (TENANT_ZERO_ID, workspace_id)
    )


async def test_a_box_deleted_before_automatic_removal_is_removed_too(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A deleted box never named for removal has a disk nothing would remove:
    the deletion names it, and waits for it like any other."""
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    machine_id = await _machine(session_factory, user, "box")
    async with session_factory() as session:
        machine = await session.get(CloudMachine, machine_id)
        assert machine is not None
        machine.state = "deleted"
        machine.desired_state = "deleted"
        await session.commit()
        assert await removal_state(session, machine_id) == "none"

    with pytest.raises(AccountDeletionWaiting):
        await _delete(session_factory, deletion, user, [ZERO])
    async with session_factory() as session:
        assert await removal_state(session, machine_id) == "pending"
    await _removal_runs(session_factory, machine_id)
    await _delete(session_factory, deletion, user, [ZERO])
    assert not await _exists(session_factory, User, user.id)


async def test_the_reset_shares_the_teardown_and_lifts_the_hold_after(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """One path: the reset tears down through the deletion's step (recorded
    as a reset), and an account that outlives its reset may claim again."""
    deletion, _, _ = _deletion(session_factory)
    called: list[bool] = []
    original = deletion.tear_down_machines

    async def spy(*args, **kwargs):
        called.append(kwargs["reset"])
        return await original(*args, **kwargs)

    deletion.tear_down_machines = spy  # type: ignore[method-assign]
    reset = AccountReset(
        session_factory=session_factory, purge=deletion.machines, deletion=deletion
    )
    user = await _person(session_factory)
    async with session_factory() as session:
        fresh = await session.get(User, user.id)
        assert fresh is not None
        await reset.reset(session, fresh, [ZERO], keep_login=True)
    assert called == [True]
    assert not await _deleting(session_factory, user.id)


async def test_the_mark_waits_for_a_claim_under_way(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The mark is set under the claims lock: a claim holding it finishes
    first, so the teardown sees what it made, and no claim after misses the
    mark."""
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    await _machine(session_factory, user, "box")
    async with session_factory() as claiming:
        await lock_claims(claiming)
        marking = asyncio.create_task(
            deletion.tear_down_machines(user, [ZERO], user.id, reset=False)
        )
        await asyncio.sleep(0.5)
        assert not marking.done()
        assert not await _deleting(session_factory, user.id)
        await claiming.commit()
    with pytest.raises(AccountDeletionWaiting):
        await marking
    assert await _deleting(session_factory, user.id)


async def test_an_account_with_no_machine_is_held_but_not_audited(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The hold is set even with no machine, so a claim racing the deletion
    can't make one the teardown never saw; only a teardown is audited."""
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    await deletion.tear_down_machines(user, [ZERO], user.id, reset=False)
    assert await _deleting(session_factory, user.id)
    async with session_factory() as session:
        audited = await session.scalar(
            select(ServerAuditEvent.id).where(
                ServerAuditEvent.action == ServerAuditAction.USER_MACHINES_TEARDOWN,
                ServerAuditEvent.target_id == user.id,
            )
        )
    assert audited is None


async def test_a_deletion_after_an_earlier_reset_is_audited_on_its_own(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A keep-login reset's entry doesn't stand in for a later deletion's,
    even when the deletion first finds a machine only on a later ask."""
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    await _machine(session_factory, user, "vm")
    with pytest.raises(AccountDeletionWaiting):
        await deletion.tear_down_machines(user, [ZERO], user.id, reset=True)
    await deletion.clear_deleting(user.id)
    # The reset's machine is long gone by the deletion.
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            delete(MachineWorkspace).where(MachineWorkspace.owner_id == user.id)
        )
        await session.commit()
    async with session_factory() as session:
        await session.execute(
            delete(CloudMachine).where(CloudMachine.owner_id == user.id)
        )
        await session.commit()
    # The deletion's first ask finds nothing; a claim makes one meanwhile.
    await deletion.tear_down_machines(user, [ZERO], user.id, reset=False)
    await _machine(session_factory, user, "vm")
    with pytest.raises(AccountDeletionWaiting):
        await deletion.tear_down_machines(user, [ZERO], user.id, reset=False)
    async with session_factory() as session:
        kinds = list(
            await session.scalars(
                select(ServerAuditEvent.details["for"].astext)
                .where(
                    ServerAuditEvent.action == ServerAuditAction.USER_MACHINES_TEARDOWN,
                    ServerAuditEvent.target_id == user.id,
                )
                .order_by(ServerAuditEvent.occurred_at)
            )
        )
    assert kinds == ["reset", "deletion"]


async def test_a_reset_refused_after_the_teardown_lifts_the_hold(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A purge refusing after the teardown (a race `_plan` didn't see) leaves
    the account as it was, able to claim again, as a deletion does."""
    deletion, _, _ = _deletion(session_factory)
    user_id, _, solo, _ = await _solo_workspace(session_factory)

    async def refused(*_args, **_kwargs):
        raise PurgeRefused("Someone joined meanwhile.")

    monkeypatch.setattr(deletion.machines, "run", refused)
    reset = AccountReset(
        session_factory=session_factory, purge=deletion.machines, deletion=deletion
    )
    async with session_factory() as session:
        user = await session.get(User, user_id)
        assert user is not None
        with pytest.raises(AccountDeletionRefused):
            await reset.reset(
                session,
                user,
                [Workspace(id=solo, name="Solo", role="admin")],
                keep_login=True,
            )
    assert not await _deleting(session_factory, user_id)


@pytest.mark.parametrize(
    ("step", "snapshot", "told"),
    [
        ("done", "snap-0123456789abcdef0", True),
        ("rolled_back", "snap-0123456789abcdef0", True),
        ("cleaned", "snap-0123456789abcdef0", True),
        ("cleaned", None, False),
        ("frozen", "snap-0123456789abcdef0", False),
    ],
)
async def test_the_notice_tells_of_a_copy_exactly_when_one_is_handed_over(
    session_factory: async_sessionmaker[AsyncSession],
    step: str,
    snapshot: str | None,
    told: bool,
) -> None:
    """The dialog's "copy from before your move" follows the hand-over's own
    rule (`leftovers_of`): any finished move with something left outside
    Switch, a `cleaned` one included."""
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    machine_id = await _machine(session_factory, user, "box")
    assert (await deletion.machine_notice(user.id)).pre_move_copy is False
    now = datetime.now(UTC)
    async with session_factory() as session:
        session.add(
            HostedMigration(
                owner_id=user.id,
                machine_id=machine_id,
                step=step,
                snapshot_id=snapshot,
                started_at=now,
                updated_at=now,
            )
        )
        await session.commit()
    notice = await deletion.machine_notice(user.id)
    assert notice.kind == "box"
    assert notice.pre_move_copy is told


async def _box_in(session_factory, user: User, tenant_id: str) -> str:
    """The person's box for `tenant_id`, one box per workspace."""
    async with tenant_session(session_factory, tenant_id) as session:
        machine = await seed_machine(
            session,
            owner_id=user.id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
            backend="box",
        )
        await session.commit()
        assert machine.tenant_id == tenant_id
        return machine.id


async def test_every_box_goes_one_per_workspace_before_the_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A box in each workspace the person uses: each is torn down, and the
    account goes only once every disk is confirmed removed."""
    deletion, _, _ = _deletion(session_factory)
    user = await _person(session_factory)
    second, third = (
        await _workspace(session_factory, user),
        await _workspace(session_factory, user),
    )
    boxes = [
        await _box_in(session_factory, user, TENANT_ZERO_ID),
        await _box_in(session_factory, user, second.id),
        await _box_in(session_factory, user, third.id),
    ]
    workspaces = [ZERO, second, third]
    notice = await deletion.machine_notice(user.id)
    assert (notice.kind, notice.boxes) == ("box", 3)

    with pytest.raises(AccountDeletionWaiting) as waiting:
        await _delete(session_factory, deletion, user, workspaces)
    for box in boxes:
        assert any(box in line for line in waiting.value.waiting)
        async with session_factory() as session:
            machine = await session.get(CloudMachine, box)
            assert machine is not None and machine.desired_state == "deleted"

    for box in boxes:
        await _scaler_stops(session_factory, box)
    # Two of three disks removed: still waiting, the account kept.
    await _removal_runs(session_factory, boxes[0])
    await _removal_runs(session_factory, boxes[1])
    with pytest.raises(AccountDeletionWaiting) as waiting:
        await _delete(session_factory, deletion, user, workspaces)
    assert [line for line in waiting.value.waiting if boxes[2] in line]
    assert await _exists(session_factory, User, user.id)

    await _removal_runs(session_factory, boxes[2])
    await _delete(session_factory, deletion, user, workspaces)
    assert not await _exists(session_factory, User, user.id)
    for box in boxes:
        assert not await _exists(session_factory, CloudMachine, box)


async def test_a_reset_tears_down_every_box(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A reset reaches every box the person has, one per workspace of their
    organization."""
    deletion, _, _ = _deletion(session_factory)
    reset = AccountReset(
        session_factory=session_factory, purge=deletion.machines, deletion=deletion
    )
    user_id, _, solo, organization_id = await _solo_workspace(session_factory)
    second = f"{solo}-2"
    async with session_factory() as session:
        session.add(
            Tenant(
                id=second, slug=second, name="Second", organization_id=organization_id
            )
        )
        await session.flush()
        session.add(TenantMember(tenant_id=second, user_id=user_id, role="admin"))
        await session.commit()
        user = await session.get(User, user_id)
        assert user is not None
    boxes = [
        await _box_in(session_factory, user, solo),
        await _box_in(session_factory, user, second),
    ]
    workspaces = [
        Workspace(id=solo, name="Solo", role="admin"),
        Workspace(id=second, name="Second", role="admin"),
    ]
    async with session_factory() as session:
        fresh = await session.get(User, user_id)
        assert fresh is not None
        with pytest.raises(AccountDeletionWaiting):
            await reset.reset(session, fresh, workspaces, keep_login=True)
    for box in boxes:
        async with session_factory() as session:
            machine = await session.get(CloudMachine, box)
            assert machine is not None and machine.desired_state == "deleted"

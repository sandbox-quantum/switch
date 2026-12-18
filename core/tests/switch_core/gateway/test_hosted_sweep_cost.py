"""What a hosted sweep pass costs in statements, at thousands of boxes.

The lifecycle sweep (`sweep_hosted_machines`) and the box image update
(`box_update_pass`) run every 15 seconds over every machine. Each used to
read, box by box, which workspaces it serves, its agents, its owner's
suspension, its update record and its turns, and lock every box it looked
at: about 8 statements a box for the lifecycle sweep alone.

Every box serves a workspace of its own, and row-level security lets a read
see one workspace at a time, so what a box serves and its turns cost a
statement or two a workspace. What the batching buys, measured here with
every box in a workspace of its own, as in production, and run as the role
Core runs as there:

- the lifecycle sweep reads nothing for an awake box that isn't idle: a pass
  over 5,000 runs the same statements as over three, but for the enrolment
  code clear, once a minute, at two statements a workspace;
- the box image update reads a box behind the target in about four
  statements a workspace, where it was about seventeen.

Against real Postgres.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import box_cluster
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AgentController,
    CloudMachine,
    MachineWorkspace,
    Tenant,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.hosted_machine_store import (
    workspaces_on,
    workspaces_on_many,
)
from switch_core.gateway import hosted_controller
from switch_core.gateway.hosted_controller import sweep_hosted_machines
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.tenant_context import no_tenant, tenant_scope
from switch_core.visibility.box_updates import UpdateTarget, box_update_pass
from tests.conftest import RLSHarness
from tests.switch_core.gateway.test_hosted_sweep_equivalence import _old_lifecycles
from tests.switch_core.hosted_machine_helpers import (
    add_tenant,
    add_workspace,
    link_controller,
    seed_machine,
)
from tests.switch_core.statement_counts import StatementCounts

OLD_DIGEST = "sha256:" + "a" * 64
TARGET_IMAGE = "registry.example/box@sha256:" + "b" * 64
MANY = 5_000
# Rows per insert: asyncpg takes at most 32,767 bind parameters a statement.
CHUNK = 1_000


async def _boxes(
    factory: async_sessionmaker[AsyncSession], count: int, now: datetime
) -> list[str]:
    """`count` awake boxes, each in a workspace of its own with its own owner
    and controller, on the old image, its controller reporting a session
    running and up a minute: not idle, not quiet, nothing for either sweep to
    do. Written as the database's owner, many workspaces at once."""
    ids: list[str] = []
    for first in range(0, count, CHUNK):
        tenants: list[dict] = []
        users, controllers, machines, rows = [], [], [], []
        for _ in range(min(CHUNK, count - first)):
            user_id, controller_id = str(uuid.uuid4()), str(uuid.uuid4())
            tenant_id = f"t-{uuid.uuid4().hex}"
            tenants.append({"id": tenant_id, "slug": tenant_id, "name": tenant_id})
            machine_id, row_id = str(uuid.uuid4()), str(uuid.uuid4())
            users.append(
                {
                    "id": user_id,
                    "name": "u",
                    "email": f"{user_id}@example.test",
                    "role": "user",
                }
            )
            controllers.append(
                {
                    "tenant_id": tenant_id,
                    "id": controller_id,
                    "owner_id": user_id,
                    "name": "Switch Cloud",
                    "kind": "ec2",
                }
            )
            machines.append(
                {
                    "id": machine_id,
                    "owner_id": user_id,
                    "tenant_id": tenant_id,
                    "backend": "box",
                    "state": "ready",
                    "desired_state": "running",
                    "revision": 1,
                    "active_at": now - timedelta(hours=1),
                    "created_at": now - timedelta(hours=1),
                    "updated_at": now - timedelta(hours=1),
                    "heartbeat": {
                        "box": {"image": OLD_DIGEST},
                        "controllers": {
                            row_id: {
                                "at": now.isoformat(),
                                "sessions_running": 1,
                                "started_at": (now - timedelta(minutes=1)).isoformat(),
                            }
                        },
                    },
                }
            )
            rows.append(
                {
                    "tenant_id": tenant_id,
                    "id": row_id,
                    "machine_id": machine_id,
                    "owner_id": user_id,
                    "controller_id": controller_id,
                    "created_at": now - timedelta(hours=1),
                }
            )
            ids.append(machine_id)
        async with factory() as session:
            await session.execute(insert(Tenant), tenants)
            await session.execute(insert(User), users)
            await session.execute(insert(AgentController), controllers)
            await session.execute(insert(CloudMachine), machines)
            await session.execute(insert(MachineWorkspace), rows)
            await session.commit()
    return ids


async def _awake(factory: async_sessionmaker[AsyncSession], ids: list[str]) -> int:
    async with factory() as session:
        return int(
            await session.scalar(
                select(func.count()).where(
                    CloudMachine.id.in_(ids),
                    CloudMachine.desired_state == "running",
                    CloudMachine.stop_reason.is_(None),
                )
            )
            or 0
        )


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        hosted_idle_stop_minutes=30,
        hosted_disk_retention_days=7,
        hosted_onboarding_grace_hours=0,
        hosted_launch_capacity=5,
        hosted_launch_capacity_per_workspace=0,
        hosted_boxes_per_person=0,
        hosted_pool_size=0,
        hosted_agents_enabled=True,
        hosted_provisions_per_minute=5,
        hosted_box_ceiling=50,
    )


@dataclass(frozen=True)
class Db:
    """The database as its owner, to write thousands of boxes at once, and
    as the role Core runs as in production, which row-level security applies
    to, for the sweeps, with every statement they run counted."""

    setup: async_sessionmaker[AsyncSession]
    sweep: async_sessionmaker[AsyncSession]
    counts: StatementCounts


@pytest_asyncio.fixture
async def db(rls_harness: RLSHarness) -> AsyncIterator[Db]:
    counts = StatementCounts(rls_harness.restricted_engine)
    try:
        with tenant_scope(TENANT_ZERO_ID):
            yield Db(rls_harness.owner, rls_harness.restricted, counts)
    finally:
        counts.close()


async def _lifecycle_pass(
    db: Db, now: datetime, monkeypatch: pytest.MonkeyPatch, *, codes: bool
) -> int:
    """One lifecycle pass's statements, with the once-a-minute enrolment code
    clear in it or not."""
    monkeypatch.setattr(hosted_controller, "_codes_cleared_at", None if codes else now)
    settings = HostedControllerSettings(
        allowed_tenant_ids=[TENANT_ZERO_ID],
        allowed_user_ids=["*"],
        token="t" * 32,
        agent_api_endpoint="https://switch.example.com/api/agent",
    )
    with db.counts.scope("lifecycle") as scope, no_tenant():
        async with db.sweep() as session:
            await sweep_hosted_machines(
                session,
                db.sweep,
                _config(),  # type: ignore[arg-type]
                settings,
                now,
            )
            await session.commit()
    return scope.count


async def test_a_lifecycle_pass_reads_nothing_for_awake_boxes_in_use(
    db: Db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over 3 boxes and over 5,000, each in a workspace of its own: the same
    statements, but for the code clear's two a workspace once a minute."""
    monkeypatch.setattr(box_cluster, "_process_on", True)
    now = datetime.now(UTC)
    few_ids = await _boxes(db.setup, 3, now)
    few = await _lifecycle_pass(db, now, monkeypatch, codes=False)
    few_codes = await _lifecycle_pass(db, now, monkeypatch, codes=True)

    many_ids = few_ids + await _boxes(db.setup, MANY - 3, now)
    many = await _lifecycle_pass(db, now, monkeypatch, codes=False)
    many_codes = await _lifecycle_pass(db, now, monkeypatch, codes=True)
    with db.counts.scope("as it was") as before, no_tenant():
        async with db.sweep() as session:
            candidates = list(await session.scalars(select(CloudMachine)))
            await _old_lifecycles(session, db.sweep, candidates, _config(), now)
            await session.commit()

    print(
        f"lifecycle pass, 3 / {MANY} boxes: {few} / {many} statements; "
        f"with the code clear {few_codes} / {many_codes}; "
        f"the per-box loop it replaced {before.count}"
    )
    assert many == few
    assert many_codes - few_codes <= 2 * (MANY - 3)
    # Nothing was due: every box is still awake, as before.
    assert await _awake(db.setup, many_ids) == MANY


async def test_a_box_update_pass_costs_a_few_statements_a_workspace(
    db: Db,
) -> None:
    """Every box behind the target, each in a workspace of its own and up
    only a minute, so none is quiet yet: what each serves and its turns are
    read a workspace at a time, so the cost grows with the workspaces, at
    about four statements each."""
    now = datetime.now(UTC)
    # Published now at `low`: due in two days, so only a quiet box would stop.
    run = box_update_pass(db.sweep, UpdateTarget(TARGET_IMAGE, "low", now), _no_notice)

    few_ids = await _boxes(db.setup, 3, now)
    with db.counts.scope("few") as few, no_tenant():
        first = await run(now)
    assert set(first.waiting) >= set(few_ids) and first.stopped == []

    many_ids = few_ids + await _boxes(db.setup, MANY - 3, now)
    with db.counts.scope("many") as many, no_tenant():
        second = await run(now)
    assert set(second.waiting) >= set(many_ids) and second.stopped == []

    print(f"box update pass, 3 / {MANY} boxes: {few.count} / {many.count} statements")
    assert many.count <= 4 * MANY + few.count
    assert await _awake(db.setup, many_ids) == MANY


async def _no_notice(**_notice: object) -> None:
    raise AssertionError("nothing is due a notice")


async def test_many_machines_read_at_once_match_each_read_alone(
    db: Db,
) -> None:
    """`workspaces_on_many` answers what `workspaces_on` answers machine by
    machine: a v1 machine serving two workspaces (oldest first), a box with
    another workspace's row left on it (not served), a box with a controller
    and one serving nothing."""
    other = f"t-{uuid.uuid4().hex[:8]}"
    async with db.setup() as session:
        await add_tenant(session, other)
        owner = User(
            name="u", email=f"u-{uuid.uuid4().hex[:8]}@example.test", role="user"
        )
        session.add(owner)
        await session.commit()
        owner_id = owner.id
    now = datetime.now(UTC)
    async with tenant_session(db.setup, TENANT_ZERO_ID) as session:
        v1 = await seed_machine(
            session,
            owner_id=owner_id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
        )
        box = await seed_machine(
            session,
            owner_id=owner_id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
            backend="box",
        )
        await link_controller(session, box)
        await session.commit()
        v1_id, box_id = v1.id, box.id
    async with tenant_session(db.setup, other) as session:
        lonely = await seed_machine(
            session,
            owner_id=owner_id,
            state="ready",
            desired_state="running",
            stop_reason=None,
            revision=1,
            backend="box",
        )
        v1_row = await session.get(CloudMachine, v1_id)
        box_row = await session.get(CloudMachine, box_id)
        assert v1_row is not None and box_row is not None
        await add_workspace(session, v1_row, created_at=now - timedelta(days=1))
        await add_workspace(session, box_row, created_at=now)
        await session.commit()
        lonely_id = lonely.id
    async with db.setup() as session:
        await session.execute(
            delete(MachineWorkspace).where(MachineWorkspace.machine_id == lonely_id)
        )
        await session.commit()

    ids = [v1_id, box_id, lonely_id]
    together = await workspaces_on_many(db.sweep, ids)

    assert together == {
        machine_id: await workspaces_on(db.sweep, machine_id) for machine_id in ids
    }
    assert [w.tenant_id for w in together[v1_id]] == [other, TENANT_ZERO_ID]
    assert [w.tenant_id for w in together[box_id]] == [TENANT_ZERO_ID]
    assert together[box_id][0].controller_id is not None
    assert together[lonely_id] == []
    assert await workspaces_on_many(db.sweep, []) == {}

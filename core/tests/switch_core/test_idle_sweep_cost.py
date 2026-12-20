"""What one pass of each background sweep costs when nothing is due.

Each of these sweeps runs every few seconds or every minute, most of them on
every process. They used to bind every tenant in turn to find the few with
work, so an idle server paid a transaction per tenant per pass. Each now asks
the database which tenants have something due (`db/tenant_lookup.py`) and
visits only those, so a pass over an idle server is one statement however
many tenants there are. That is what is pinned here, alongside the other
half: a tenant with something due, among many with nothing, is still the one
visited, whichever process left the work behind.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.agent_connections import (
    AgentConnectionRegistry,
)
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.config import SwitchConfig
from switch_core.db.models import (
    AgentEventRow,
    AgentRuntimeState,
    ApprovalRequest,
    PendingAttachmentGroup,
    PersonErasure,
    RoomSchedule,
    Tenant,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_runtime_state_store import AgentRuntimeStateStore
from switch_core.main import expire_agent_events_once, sweep_attachment_groups_once
from switch_core.retention.erasure import erase_due
from switch_core.room_schedules import RoomScheduler, ScheduleLimits
from switch_core.session_activity.maintenance import maintain_once
from switch_core.tenant_context import current_tenant_id, no_tenant
from tests.db_buffer import seed_agent, seed_room
from tests.switch_core.statement_counts import StatementCounts


def _scheduler(
    session_factory: async_sessionmaker[AsyncSession], lifecycle: Any
) -> RoomScheduler:
    return RoomScheduler(
        session_factory,
        lifecycle,
        ScheduleLimits.from_config(SwitchConfig.model_construct()),
        clock=lambda: 0.0,
    )


IDLE_TENANTS = 20


async def _add_tenants(
    session_factory: async_sessionmaker[AsyncSession], count: int
) -> list[str]:
    ids = [f"idle-{uuid.uuid4().hex[:10]}" for _ in range(count)]
    with no_tenant():
        async with session_factory() as session:
            session.add_all(Tenant(id=i, slug=i, name=i) for i in ids)
            await session.commit()
    return ids


async def _statements_per_pass(
    session_factory: async_sessionmaker[AsyncSession],
    statement_counts: StatementCounts,
    one_pass: Callable[[], Awaitable[object]],
) -> tuple[int, int]:
    """Statements one pass runs over a database with only tenant zero, then
    over the same database with `IDLE_TENANTS` more, none with anything due."""
    with no_tenant(), statement_counts.scope("one tenant") as few:
        await one_pass()
    await _add_tenants(session_factory, IDLE_TENANTS)
    with no_tenant(), statement_counts.scope("many tenants") as many:
        await one_pass()
    return few.count, many.count


class _NeverCalled:
    """Stands in for what a sweep hands a tenant's work to, when no tenant
    should have any."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"{name} was called with nothing due")


def _runtime_state_sweep(
    session_factory: async_sessionmaker[AsyncSession], swept: list[str]
) -> AgentCore:
    core = object.__new__(AgentCore)
    core.session_factory = session_factory  # type: ignore[assignment]
    core.connections = AgentConnectionRegistry()
    core.agent_runtime_state_store = AgentRuntimeStateStore()

    async def sweep_one(agent_id: str, room_id: str) -> None:
        swept.append(current_tenant_id() or "")

    core._sweep_one_runtime_state = sweep_one  # type: ignore[method-assign]
    return core


class _Lifecycle:
    """Records which tenants the scheduler asked for an admin client in, and
    has none, so nothing is posted."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    def get_by_type(self, _client_type: str, tenant_id: str) -> list[Any]:
        self.asked.append(tenant_id)
        return []


class TestAnIdlePassIsOneStatement:
    async def test_the_attachment_group_sweep(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        statement_counts: StatementCounts,
    ) -> None:
        router: Any = _NeverCalled()
        counts = await _statements_per_pass(
            session_factory,
            statement_counts,
            lambda: sweep_attachment_groups_once(session_factory, router),
        )
        assert counts == (1, 1)

    async def test_the_runtime_state_sweep(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        statement_counts: StatementCounts,
    ) -> None:
        swept: list[str] = []
        core = _runtime_state_sweep(session_factory, swept)
        counts = await _statements_per_pass(
            session_factory, statement_counts, core.sweep_runtime_states
        )
        assert counts == (1, 1)
        assert swept == []

    async def test_the_erasure_loop(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        statement_counts: StatementCounts,
    ) -> None:
        service: Any = _NeverCalled()
        counts = await _statements_per_pass(
            session_factory,
            statement_counts,
            lambda: erase_due(session_factory, service),
        )
        assert counts == (1, 1)

    async def test_agent_event_retention(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        statement_counts: StatementCounts,
    ) -> None:
        async def expire(tenant_id: str) -> int:
            raise AssertionError(f"expire was called for {tenant_id} with nothing due")

        buffer: Any = SimpleNamespace(
            retention_cutoff=lambda: datetime.now(UTC) - timedelta(hours=1),
            expire=expire,
        )
        counts = await _statements_per_pass(
            session_factory,
            statement_counts,
            lambda: expire_agent_events_once(session_factory, buffer),
        )
        assert counts == (1, 1)

    async def test_approval_expiry(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        statement_counts: StatementCounts,
    ) -> None:
        counts = await _statements_per_pass(
            session_factory,
            statement_counts,
            lambda: maintain_once(session_factory, None, prune=False),
        )
        assert counts == (1, 1)

    async def test_room_schedules(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        statement_counts: StatementCounts,
    ) -> None:
        lifecycle = _Lifecycle()
        scheduler = _scheduler(session_factory, lifecycle)
        counts = await _statements_per_pass(
            session_factory,
            statement_counts,
            lambda: scheduler.fire_due(datetime.now(UTC)),
        )
        assert counts == (1, 1)
        assert lifecycle.asked == []


@pytest.fixture
async def busy_tenant(session_factory: async_sessionmaker[AsyncSession]) -> str:
    """One tenant among `IDLE_TENANTS` others, with an agent in a room, for a
    test to leave work due in."""
    await _add_tenants(session_factory, IDLE_TENANTS)
    (tenant_id,) = await _add_tenants(session_factory, 1)
    await seed_room(session_factory, "room-1", tenant_id=tenant_id)
    await seed_agent(session_factory, "agent-1", tenant_id=tenant_id)
    return tenant_id


async def _add(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str, row: Any
) -> None:
    async with tenant_session(session_factory, tenant_id) as session:
        session.add(row)
        await session.commit()


class TestWorkThatIsDueIsStillFound:
    """The row is all a sweep needs: whichever process wrote it, and whether
    or not that process is still running, the next pass finds its tenant."""

    async def test_a_post_whose_wait_is_over(
        self, session_factory: async_sessionmaker[AsyncSession], busy_tenant: str
    ) -> None:
        await _add(
            session_factory,
            busy_tenant,
            PendingAttachmentGroup(
                tenant_id=busy_tenant,
                room_id="room-1",
                group_id="g-1",
                total=2,
                from_seq=1,
                deadline=datetime.now(UTC) - timedelta(seconds=1),
            ),
        )
        flushed: list[str] = []

        async def flush_due_groups(tenant_id: str) -> int:
            flushed.append(tenant_id)
            return 0

        router: Any = SimpleNamespace(flush_due_groups=flush_due_groups)
        with no_tenant():
            await sweep_attachment_groups_once(session_factory, router)

        assert flushed == [busy_tenant]

    async def test_a_runtime_state_that_is_not_idle(
        self, session_factory: async_sessionmaker[AsyncSession], busy_tenant: str
    ) -> None:
        await _add(
            session_factory,
            busy_tenant,
            AgentRuntimeState(
                tenant_id=busy_tenant,
                agent_id="agent-1",
                room_id="room-1",
                state="working",
            ),
        )
        swept: list[str] = []

        with no_tenant():
            await _runtime_state_sweep(session_factory, swept).sweep_runtime_states()

        assert swept == [busy_tenant]

    async def test_a_queued_erasure(
        self, session_factory: async_sessionmaker[AsyncSession], busy_tenant: str
    ) -> None:
        await _add(
            session_factory,
            busy_tenant,
            PersonErasure(tenant_id=busy_tenant, external_user_ids=[]),
        )
        worked: list[str] = []

        async def work_once(_now: datetime) -> None:
            worked.append(current_tenant_id() or "")

        service: Any = SimpleNamespace(work_once=work_once)
        with no_tenant():
            await erase_due(session_factory, service)

        assert worked == [busy_tenant]

    async def test_an_agent_event_past_retention(
        self, session_factory: async_sessionmaker[AsyncSession], busy_tenant: str
    ) -> None:
        now = datetime.now(UTC)
        await _add(
            session_factory,
            busy_tenant,
            AgentEventRow(
                tenant_id=busy_tenant,
                agent_id="agent-1",
                seq=1,
                room_id="room-1",
                room_seq=1,
                type="message",
                payload={},
                notifiable=True,
                created_at=now - timedelta(hours=2),
            ),
        )
        expired: list[str] = []

        async def expire(tenant_id: str) -> int:
            expired.append(tenant_id)
            return 1

        buffer: Any = SimpleNamespace(
            retention_cutoff=lambda: now - timedelta(hours=1), expire=expire
        )
        with no_tenant():
            await expire_agent_events_once(session_factory, buffer)

        assert expired == [busy_tenant]

    async def test_an_approval_request_past_its_expiry(
        self, session_factory: async_sessionmaker[AsyncSession], busy_tenant: str
    ) -> None:
        await _add(
            session_factory,
            busy_tenant,
            ApprovalRequest(
                tenant_id=busy_tenant,
                agent_id="agent-1",
                session_id="s-1",
                request_id="r-1",
                turn_id="t-1",
                kind="approval",
                title="May I?",
                options=[],
                questions=[],
                expires_at=datetime.now(UTC) - timedelta(seconds=1),
            ),
        )

        with no_tenant():
            await maintain_once(session_factory, None, prune=False)

        async with tenant_session(session_factory, busy_tenant) as session:
            request = await session.get(
                ApprovalRequest, (busy_tenant, "agent-1", "s-1", "r-1")
            )
        assert request is not None
        assert request.state == "expired"

    async def test_a_room_schedule_due_to_run(
        self, session_factory: async_sessionmaker[AsyncSession], busy_tenant: str
    ) -> None:
        async with tenant_session(session_factory, busy_tenant) as session:
            author = User(name="author", email=f"{uuid.uuid4().hex}@test", role="user")
            session.add(author)
            await session.flush()
            session.add(
                RoomSchedule(
                    tenant_id=busy_tenant,
                    room_id="room-1",
                    author_id=author.id,
                    agent_ids=[],
                    text="stand-up",
                    cron="0 9 * * *",
                    timezone="UTC",
                    next_run_at=datetime.now(UTC) - timedelta(seconds=1),
                )
            )
            await session.commit()
        lifecycle = _Lifecycle()

        with no_tenant():
            await _scheduler(session_factory, lifecycle).fire_due(datetime.now(UTC))

        assert lifecycle.asked == [busy_tenant]

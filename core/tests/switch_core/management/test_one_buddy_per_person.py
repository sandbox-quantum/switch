"""One switch-buddy per person per workspace (`template_runs.one_buddy_per_person`),
through the real management service: a second run of switch-buddy's template
for someone who has one is refused with `buddy_exists`, from Switch Console or
the dashboard and from an agent alike, and of two runs at once only one makes
a buddy."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core import template_runs
from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.operations import definitions
from switch_core.db.models import TENANT_ZERO_ID, Agent, AgentDefinition, User
from switch_core.db.session_scope import tenant_session
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway import rooms as gateway_rooms
from switch_core.gateway.rooms import router as rooms_router
from switch_core.management.template_updates import BUDDY_ID
from switch_core.telemetry.buddies import buddy_of
from switch_core.template_runs import (
    AgentsNotCreated,
    NewAgentPlan,
    one_buddy_per_person,
)
from tests.switch_core.management.harness import (
    Harness,
    add_member,
    build_harness,
    cookies_for,
    enroll_console,
)
from tests.switch_core.management.test_agent_operations import _NoRooms, _online
from tests.switch_core.management.test_template_updates import (
    _as,
    _buddy,
    _create_buddy,
)


@pytest.fixture(autouse=True)
def _short_listen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gateway_rooms, "LISTEN_TIMEOUT_SECONDS", 0.1)


@pytest.fixture
def harness(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[Harness]:
    harness = build_harness(session_factory)
    harness.protocol.config.feature_flags = {  # type: ignore[attr-defined]
        "agent_management": True,
        "additional_agent_providers": True,
    }
    harness.protocol.config.template_max_bytes = 64 * 1024  # type: ignore[attr-defined]
    harness.protocol.room_yaml_service = _NoRooms  # type: ignore[assignment,method-assign]
    previous = op_context._protocol
    op_context.init_operations_protocol(harness.protocol)
    harness.gateway_app.include_router(rooms_router, prefix="/rooms")
    harness.gateway_app.dependency_overrides[gw_deps.get_room_yaml_service] = lambda: (
        _NoRooms()
    )
    try:
        yield harness
    finally:
        op_context._protocol = previous


@pytest.fixture
async def client(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    async with harness.client() as client:
        yield client


async def _run_buddy(
    client: httpx.AsyncClient, owner: User, name: str
) -> httpx.Response:
    return await client.post(
        "/gateway/rooms/from-template-document",
        json={
            "template": _buddy().content,
            "template_name": "switch-buddy",
            "template_id": BUDDY_ID,
            "inputs": {"agent_name": name, "provider": "claude"},
        },
        cookies=cookies_for(owner),
    )


async def _agents_of(harness: Harness, owner: User) -> list[str]:
    async with harness.session_factory() as session:
        return sorted(
            (
                await session.scalars(
                    select(Agent.name).where(
                        Agent.tenant_id == TENANT_ZERO_ID, Agent.owner_id == owner.id
                    )
                )
            ).all()
        )


async def test_a_second_buddy_is_refused_naming_the_first(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    await _create_buddy(harness, client, owner, "switch-buddy-ada")

    response = await _run_buddy(client, owner, "switch-buddy-ada-2")

    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "agents_not_created"
    assert [p["code"] for p in body["problems"]] == ["buddy_exists"]
    assert "'switch-buddy-ada'" in body["problems"][0]["message"]
    assert await _agents_of(harness, owner) == ["switch-buddy-ada"]


async def test_another_persons_buddy_does_not_count(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    ada = await add_member(harness.session_factory, "ada")
    grace = await add_member(harness.session_factory, "grace")
    await _create_buddy(harness, client, ada, "switch-buddy-ada")

    await _create_buddy(harness, client, grace, "switch-buddy-grace")

    assert await _agents_of(harness, grace) == ["switch-buddy-grace"]


async def test_a_deleted_buddy_can_be_made_again(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    first = await _create_buddy(harness, client, owner, "switch-buddy-ada")
    await harness.protocol.delete_agent(agent_id=first)

    response = await _run_buddy(client, owner, "switch-buddy-ada-2")

    assert response.status_code == 201, response.text
    assert await _agents_of(harness, owner) == ["switch-buddy-ada-2"]


async def test_of_two_runs_at_once_only_one_makes_a_buddy(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    controller = await enroll_console(harness, client, owner)
    await _online(client, controller)

    responses = await asyncio.gather(
        _run_buddy(client, owner, "switch-buddy-ada"),
        _run_buddy(client, owner, "switch-buddy-ada-2"),
    )

    assert sorted(r.status_code for r in responses) == [201, 409], [
        r.text for r in responses
    ]
    (refused,) = [r.json() for r in responses if r.status_code == 409]
    assert [p["code"] for p in refused["problems"]] == ["buddy_exists"]
    assert len(await _agents_of(harness, owner)) == 1


async def test_the_lock_is_released_after_a_refusal(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    await _create_buddy(harness, client, owner, "switch-buddy-ada")
    assert (await _run_buddy(client, owner, "switch-buddy-ada-2")).status_code == 409

    key = f"switch-buddy:{TENANT_ZERO_ID}:{owner.id}"
    async with harness.session_factory() as session:
        free = (
            await session.execute(
                select(func.pg_try_advisory_lock(func.hashtextextended(key, 0)))
            )
        ).scalar()
        assert free
        await session.execute(
            select(func.pg_advisory_unlock(func.hashtextextended(key, 0)))
        )


async def test_an_agent_running_the_template_for_its_owner_is_refused(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    buddy_id = await _create_buddy(harness, client, owner, "switch-buddy-ada")

    with pytest.raises(AgentsNotCreated) as refused:
        await _as(
            buddy_id,
            definitions.run_template,
            template_id=BUDDY_ID,
            inputs={"agent_name": "switch-buddy-ada-2", "provider": "claude"},
        )

    assert [p.code for p in refused.value.problems] == ["buddy_exists"]
    assert "'switch-buddy-ada'" in str(refused.value)
    assert await _agents_of(harness, owner) == ["switch-buddy-ada"]


def _key(owner: User) -> str:
    return f"switch-buddy:{TENANT_ZERO_ID}:{owner.id}"


async def _lock_is_free(
    session_factory: async_sessionmaker[AsyncSession], owner: User
) -> bool:
    lock = func.hashtextextended(_key(owner), 0)
    async with session_factory() as session:
        free = bool(
            (await session.execute(select(func.pg_try_advisory_lock(lock)))).scalar()
        )
        if free:
            await session.execute(select(func.pg_advisory_unlock(lock)))
        return free


async def _holder_of_lock(
    session_factory: async_sessionmaker[AsyncSession], owner: User
) -> tuple[int, str]:
    """The backend holding `owner`'s buddy lock, and its state."""
    async with session_factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT l.pid, a.state FROM pg_locks l "
                    "JOIN pg_stat_activity a ON a.pid = l.pid "
                    "WHERE l.locktype = 'advisory' AND l.granted "
                    "AND ((l.classid::bigint << 32) | l.objid::bigint) "
                    "= hashtextextended(:key, 0)"
                ),
                {"key": _key(owner)},
            )
        ).one()
        return int(row.pid), str(row.state)


def _plan() -> NewAgentPlan:
    return NewAgentPlan(
        slot="buddy",
        name="switch-buddy-ada",
        description="",
        display_name=None,
        icon_url=None,
        instructions="",
        provider="claude",
        machine="laptop",
        model=None,
        advanced_config={},
        isolation="none",
        auto_mode=False,
        auto_approve=False,
        directory=None,
        addressing="owner",
        can_manage_agents=False,
    )


async def _released() -> None:
    await asyncio.gather(*template_runs._releasing)


async def test_a_run_waiting_past_the_deadline_is_refused_as_retryable(
    harness: Harness, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(template_runs, "BUDDY_LOCK_WAIT_SECONDS", 0.3)
    owner = await add_member(harness.session_factory, "ada")
    controller = await enroll_console(harness, client, owner)
    await _online(client, controller)
    lock = func.hashtextextended(_key(owner), 0)
    async with harness.session_factory() as holder:
        await holder.execute(select(func.pg_advisory_lock(lock)))
        try:
            response = await _run_buddy(client, owner, "switch-buddy-ada")
        finally:
            await holder.execute(select(func.pg_advisory_unlock(lock)))

    assert response.status_code == 409, response.text
    assert [p["code"] for p in response.json()["problems"]] == ["buddy_being_created"]
    assert await _agents_of(harness, owner) == []
    assert (await _run_buddy(client, owner, "switch-buddy-ada")).status_code == 201


async def test_the_lock_is_released_when_the_run_is_cancelled(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await add_member(session_factory, "ada")
    entered = asyncio.Event()

    async def run() -> None:
        async with one_buddy_per_person(
            session_factory, TENANT_ZERO_ID, owner.id, BUDDY_ID, [_plan()]
        ):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(run())
    await entered.wait()
    assert not await _lock_is_free(session_factory, owner)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _released()

    assert await _lock_is_free(session_factory, owner)


async def test_the_lock_is_released_when_a_waiting_run_is_cancelled(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await add_member(session_factory, "ada")
    lock = func.hashtextextended(_key(owner), 0)

    async def run() -> None:
        async with one_buddy_per_person(
            session_factory, TENANT_ZERO_ID, owner.id, BUDDY_ID, [_plan()]
        ):
            pass

    async with session_factory() as holder:
        await holder.execute(select(func.pg_advisory_lock(lock)))
        task = asyncio.create_task(run())
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _released()
        await holder.execute(select(func.pg_advisory_unlock(lock)))

    assert await _lock_is_free(session_factory, owner)


async def test_holding_the_lock_holds_no_transaction_open(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await add_member(session_factory, "ada")

    async with one_buddy_per_person(
        session_factory, TENANT_ZERO_ID, owner.id, BUDDY_ID, [_plan()]
    ):
        _, state = await _holder_of_lock(session_factory, owner)

    assert state == "idle"


async def test_a_lock_connection_lost_mid_run_does_not_fail_the_run(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    owner = await add_member(session_factory, "ada")

    async with one_buddy_per_person(
        session_factory, TENANT_ZERO_ID, owner.id, BUDDY_ID, [_plan()]
    ):
        pid, _ = await _holder_of_lock(session_factory, owner)
        async with session_factory() as session:
            await session.execute(select(func.pg_terminate_backend(pid)))

    assert await _lock_is_free(session_factory, owner)


async def test_a_buddy_no_client_lists_does_not_count(
    harness: Harness, client: httpx.AsyncClient
) -> None:
    owner = await add_member(harness.session_factory, "ada")
    first = await _create_buddy(harness, client, owner, "switch-buddy-ada")
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            delete(AgentDefinition).where(AgentDefinition.agent_id == first)
        )
        await session.commit()

    response = await _run_buddy(client, owner, "switch-buddy-ada-2")

    assert response.status_code == 201, response.text
    assert await _agents_of(harness, owner) == [
        "switch-buddy-ada",
        "switch-buddy-ada-2",
    ]
    async with tenant_session(harness.session_factory, TENANT_ZERO_ID) as session:
        telemetry_buddy = await buddy_of(session, TENANT_ZERO_ID, owner.id)
    assert telemetry_buddy is not None and telemetry_buddy.agent_id == first

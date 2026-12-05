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
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.operations import definitions
from switch_core.db.models import TENANT_ZERO_ID, Agent, User
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway import rooms as gateway_rooms
from switch_core.gateway.rooms import router as rooms_router
from switch_core.management.template_updates import BUDDY_ID
from switch_core.template_runs import AgentsNotCreated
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

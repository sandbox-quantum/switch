"""Postgres-backed multi-pod tests for AgentRequests.

Two separate `AgentRequests(session_factory=...)` instances share only the
database, mirroring two switch-core pods handling the hold and confirm turns.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.clients.agent_admin import (
    AgentRequests,
    ChangeAlreadyWaiting,
    ChangeRequest,
)
from switch_core.db.models import PendingAgentRequest, Room


async def _seed_room(
    session_factory: async_sessionmaker[AsyncSession], room_id: str = "room-1"
) -> str:
    async with session_factory() as session:
        session.add(
            Room(
                id=room_id,
                transport_room_id=f"!{room_id}:local",
                name="Test room",
                description="Test room",
            )
        )
        await session.commit()
    return room_id


def _sample_change(
    *,
    agent_name: str = "stay-on-track",
    service: str = "github",
    requested_by: str = "switch-buddy",
    owner_id: str = "user-alex",
) -> ChangeRequest:
    return ChangeRequest(
        requested_by_id="agent-buddy-1",
        requested_by=requested_by,
        owner_id=owner_id,
        agent_name=agent_name,
        agent_id="agent-target-1",
        fields=("service",),
        summary=(
            f"use Alex Rivera's `{service}` connection, access `read`",
            "reaching repositories: `acme/app`, `acme/docs`",
        ),
        action={
            "kind": "service_grant",
            "agent_id": "agent-target-1",
            "service": service,
            "access": "read",
            "resources": {"repositories": ["acme/app", "acme/docs"]},
        },
    )


async def test_hold_read_and_atomic_take_across_two_instances(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    req = _sample_change()

    await pod_a.hold_change_async(room_id, req)

    # Second pod sees the held request (case-insensitive on agent name).
    waiting = await pod_b.waiting_change_async(room_id, req.agent_name.upper())
    assert waiting is not None
    assert waiting.to_payload() == req.to_payload()

    # Second pod claims it atomically; first pod can no longer claim it.
    taken = await pod_b.take_change_async(room_id, req.agent_name)
    assert taken is not None
    assert taken.to_payload() == req.to_payload()
    assert await pod_a.take_change_async(room_id, req.agent_name) is None
    assert await pod_b.waiting_change_async(room_id, req.agent_name) is None


async def test_duplicate_hold_across_instances_raises(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    first = _sample_change(service="github")
    second = _sample_change(service="google")

    await pod_a.hold_change_async(room_id, first)
    with pytest.raises(ChangeAlreadyWaiting) as exc_info:
        await pod_b.hold_change_async(room_id, second)

    assert exc_info.value.waiting.to_payload() == first.to_payload()


async def test_expired_change_is_hidden_and_replaceable(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    first = _sample_change(service="github")
    second = _sample_change(service="google")

    await pod_a.hold_change_async(room_id, first)
    async with session_factory() as session:
        await session.execute(
            update(PendingAgentRequest)
            .where(PendingAgentRequest.room_id == room_id)
            .values(expires_at=func.now() - timedelta(seconds=5))
        )
        await session.commit()

    assert await pod_b.waiting_change_async(room_id, first.agent_name) is None
    assert await pod_b.take_change_async(room_id, first.agent_name) is None

    # A fresh hold replaces the lapsed row cleanly.
    await pod_b.hold_change_async(room_id, second)
    waiting = await pod_a.waiting_change_async(room_id, second.agent_name)
    assert waiting is not None
    assert waiting.to_payload() == second.to_payload()


async def test_deletion_request_shared_across_instances_and_claimed_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)

    await pod_a.add_async(room_id, "agent-target-1", "switch-buddy")

    taken = await pod_b.take_async(room_id, "agent-target-1")
    assert taken is not None
    assert taken.requested_by == "switch-buddy"
    assert await pod_a.take_async(room_id, "agent-target-1") is None


async def test_concurrent_holds_only_one_succeeds(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _seed_room(session_factory)
    pod_a = AgentRequests(session_factory=session_factory)
    pod_b = AgentRequests(session_factory=session_factory)
    first = _sample_change(service="github")
    second = _sample_change(service="google")

    results = await asyncio.gather(
        pod_a.hold_change_async(room_id, first),
        pod_b.hold_change_async(room_id, second),
        return_exceptions=True,
    )
    successes = [r for r in results if r is None]
    conflicts = [r for r in results if isinstance(r, ChangeAlreadyWaiting)]
    assert len(successes) == 1
    assert len(conflicts) == 1

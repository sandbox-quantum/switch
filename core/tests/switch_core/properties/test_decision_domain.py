"""Code-level property tests for Phase 3 Auto-Routing / Decision properties:

- `decision.explicit-mention-precedence`
- `decision.unavailable-fails-visibly`
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import PendingDecision
from switch_core.delivery.decision import DECISION_NOTICE
from tests.switch_core.delivery.test_conversation_journeys import ON, Journey
from tests.switch_core.delivery.test_decision_routing import (
    DecisionService,
    _owner_only,
)
from tests.switch_core.delivery.world import World, make_world


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession]) -> World:
    return await make_world(session_factory)


@pytest.mark.property("decision.explicit-mention-precedence")
async def test_explicit_mentions_bypass_decision_and_policy_holds_under_auto_route(
    world: World,
) -> None:
    """In an auto-route room:
    1. A message with an explicit `@mention` is delivered directly and NEVER
       sent to the decision service.
    2. An agent whose addressing policy forbids the sender is never handed
       the message even if the decision service picks it."""
    service = DecisionService()
    room = await Journey(world, ON, service.client(world.session_factory)).start()
    reply = await room.command("alice", "auto-route", "on", at=0)
    assert reply.startswith("Routing here is now **Auto-route**")

    # Explicit @mention bypasses both pending_decisions and the decision service.
    service.pick = "helper"
    explicit = await room.say("bob", "Hey @reviewer please check this", at=10)
    assert await room.reached(explicit) == {"reviewer"}
    assert service.requests == []
    async with world.session_factory() as session:
        pending_count = await session.scalar(
            select(func.count())
            .select_from(PendingDecision)
            .where(PendingDecision.message_key == explicit)
        )
    assert pending_count == 0

    # Addressing policy still constrains auto-routing: reviewer is owner-only (alice),
    # so bob's untagged message picked for reviewer is not delivered to reviewer.
    await _owner_only(world, "reviewer")
    service.pick = "reviewer"
    untagged = await room.say("bob", "Can someone review the deploy?", at=20)
    assert len(service.requests) == 1
    assert "reviewer" not in await room.reached(untagged)


@pytest.mark.property("decision.unavailable-fails-visibly")
async def test_unavailable_decision_service_falls_back_and_warns_visibly(
    world: World,
) -> None:
    """When the decision service returns 500:
    1. Without a fallback agent, the room receives the visible unavailability
       notice (`DECISION_NOTICE`) rather than failing silently.
    2. With a fallback triage agent configured, the triage agent receives the
       message marked `routed_reason='fallback'`."""
    service = DecisionService()
    service.status = 500
    room = await Journey(world, ON, service.client(world.session_factory)).start()
    await room.command("alice", "auto-route", "on", at=0)

    # No fallback configured -> visible unavailability notice posted to the room.
    first = await room.say("bob", "Who can help with this?", at=10)
    assert await room.reached(first) == set()
    assert DECISION_NOTICE in room.room_notices

    # Fallback configured -> triage agent gets the message with routed_reason="fallback".
    await room.command("alice", "auto-route", "fallback @reviewer", at=15)
    second = await room.say("bob", "Still need help with this!", at=20)
    assert await room.reached(second) == {"reviewer"}
    payload = (await room.payloads(second))["reviewer"]
    assert payload.routed_reason == "fallback"

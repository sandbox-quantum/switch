"""A room's routing mode and triage agent, kept in its metadata, and its
workspace's default routing mode."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TENANT_ZERO_ID, Room
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from switch_core.db.stores.room_store import (
    AUTO_ROUTE_FALLBACK_KEY,
    DECISION_NOTICE_AT_KEY,
    RoomStore,
    auto_route_fallback_in,
)
from switch_core.decision.routing import RoomRouting, RoutingMode


async def _room(session_factory: async_sessionmaker[AsyncSession]) -> str:
    async with session_factory() as session:
        room = Room(
            transport_room_id=f"!r-{uuid.uuid4().hex[:8]}:test",
            name="room",
            description="d",
            metadata_={"created_by_kind": "user"},
        )
        session.add(room)
        await session.commit()
        return room.id


async def _metadata(
    session_factory: async_sessionmaker[AsyncSession], room_id: str
) -> dict[str, object]:
    async with session_factory() as session:
        room = await session.get(Room, room_id)
        assert room is not None
        return dict(room.metadata_ or {})


@pytest.mark.parametrize(
    ("choice", "keys"),
    [
        (
            RoomRouting(RoutingMode.AUTO_ROUTE, None),
            {
                "routing": {"mode": "auto_route", "agent_id": None},
                "auto_route_on": True,
            },
        ),
        (
            RoomRouting(RoutingMode.FOLLOW_UPS, None),
            {
                "routing": {"mode": "follow_ups", "agent_id": None},
                "auto_route_on": False,
            },
        ),
        (
            RoomRouting(RoutingMode.MENTIONS_ONLY, None),
            {
                "routing": {"mode": "mentions_only", "agent_id": None},
                "auto_route_on": False,
                "follow_ups_off": True,
            },
        ),
        (
            RoomRouting(RoutingMode.ONE_AGENT, "agent-1"),
            {
                "routing": {"mode": "one_agent", "agent_id": "agent-1"},
                "auto_route_on": False,
                "main_agent_id": "agent-1",
            },
        ),
    ],
)
async def test_each_mode_is_kept_beside_the_rest_of_the_metadata(
    session_factory: async_sessionmaker[AsyncSession],
    choice: RoomRouting,
    keys: dict[str, object],
) -> None:
    """With the older switches written to match, for a release that reads
    only those."""
    room_id = await _room(session_factory)
    store = RoomStore()
    async with session_factory() as session:
        await store.set_routing(
            session, room_id, RoomRouting(RoutingMode.ONE_AGENT, "x")
        )
        await store.set_routing(session, room_id, choice)
        await session.commit()
        assert await store.routing_choice(session, room_id) == choice

    assert await _metadata(session_factory, room_id) == {
        "created_by_kind": "user",
        **keys,
    }

    async with session_factory() as session:
        await store.set_routing(session, room_id, None)
        await session.commit()
        assert await store.routing_choice(session, room_id) is None
    assert await _metadata(session_factory, room_id) == {"created_by_kind": "user"}


async def test_a_missing_room_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        with pytest.raises(ValueError, match="does not exist"):
            await RoomStore().set_routing(
                session, str(uuid.uuid4()), RoomRouting(RoutingMode.FOLLOW_UPS, None)
            )


class TestTheWorkspaceDefault:
    async def test_set_cleared_and_kept_apart_from_the_backend(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = DecisionSettingsStore()
        async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
            assert await store.default_routing(session, TENANT_ZERO_ID) is None
            await store.set_default_routing(
                session, TENANT_ZERO_ID, RoutingMode.MENTIONS_ONLY
            )
            await session.commit()
            assert await store.default_routing(session, TENANT_ZERO_ID) is (
                RoutingMode.MENTIONS_ONLY
            )
            row = await store.get(session, TENANT_ZERO_ID)
            assert row is not None and row.backend is None

            await store.save(
                session,
                TENANT_ZERO_ID,
                backend="endpoint",
                endpoint="https://decide.example.com",
                api_key_encrypted=None,
                threshold=None,
            )
            await session.commit()
            # Saving a backend keeps the default, and clearing it too.
            assert await store.default_routing(session, TENANT_ZERO_ID) is (
                RoutingMode.MENTIONS_ONLY
            )
            await store.clear(session, TENANT_ZERO_ID)
            await session.commit()
            row = await store.get(session, TENANT_ZERO_ID)
            assert row is not None and row.backend is None
            assert row.default_routing == "mentions_only"

            await store.set_default_routing(session, TENANT_ZERO_ID, None)
            await session.commit()
            # A row holding nothing is gone.
            assert await store.get(session, TENANT_ZERO_ID) is None


async def test_the_triage_agent_is_kept_in_the_metadata(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _room(session_factory)
    store = RoomStore()
    async with session_factory() as session:
        assert await store.auto_route_fallback(session, room_id) is None
        await store.set_auto_route_fallback(session, room_id, "agent-1")
        await session.commit()
        assert await store.auto_route_fallback(session, room_id) == "agent-1"
        assert auto_route_fallback_in({AUTO_ROUTE_FALLBACK_KEY: 7}) is None
        await store.set_auto_route_fallback(session, room_id, None)
        await session.commit()
        room = await session.get(Room, room_id)
        assert room is not None
        assert room.metadata_ == {"created_by_kind": "user"}


async def test_the_room_is_told_at_most_once_an_hour(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _room(session_factory)
    store = RoomStore()
    async with session_factory() as session:
        assert await store.claim_decision_notice(session, room_id, every_seconds=3600)
        await session.commit()
        assert not await store.claim_decision_notice(
            session, room_id, every_seconds=3600
        )
        await session.commit()
        # A shorter limit, as if the hour were up.
        assert await store.claim_decision_notice(session, room_id, every_seconds=0)
        await session.commit()
        room = await session.get(Room, room_id)
        await session.refresh(room)
        assert room is not None
        assert room.metadata_["created_by_kind"] == "user"
        assert DECISION_NOTICE_AT_KEY in room.metadata_


async def test_a_room_with_no_metadata_can_be_told(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        room = Room(
            transport_room_id=f"!r-{uuid.uuid4().hex[:8]}:test",
            name="bare",
            description="d",
            metadata_=None,
        )
        session.add(room)
        await session.commit()
        assert await RoomStore().claim_decision_notice(
            session, room.id, every_seconds=3600
        )

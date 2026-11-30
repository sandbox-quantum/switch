"""The limits an operator may set on what one chat bridge makes on its own:
the people it comes to know and the rooms it makes for channels. Both are off
unless set. Against real Postgres, so what is counted is what is there."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.inbound_limits import (
    DEFAULT_INBOUND_LIMITS,
    BridgeLimitReached,
    InboundLimits,
)
from switch_core.bridges.collaboration.models import InboundMessage
from switch_core.config import SwitchConfig
from switch_core.db.models import Client, CollaborationBridge, ExternalUser, Room
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_store import RoomStore


def _limits(*, people_max: int | None, auto_rooms_max: int | None) -> InboundLimits:
    return InboundLimits(
        files_per_message=10,
        downloads_at_once=4,
        people_max=people_max,
        auto_rooms_max=auto_rooms_max,
    )


def test_both_limits_are_off_unless_set() -> None:
    assert DEFAULT_INBOUND_LIMITS.people_max is None
    assert DEFAULT_INBOUND_LIMITS.auto_rooms_max is None
    assert SwitchConfig.model_fields["bridge_people_max"].default is None
    assert SwitchConfig.model_fields["bridge_auto_rooms_max"].default is None


async def _bridge_with_one_person_and_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[str, str]:
    async with session_factory() as session:
        bridge_client = Client(
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="bridge",
            type="bridge",
        )
        person = Client(
            transport_user_id=f"@person-{uuid.uuid4().hex[:8]}:test",
            display_name="alice",
            type="user",
        )
        session.add_all([bridge_client, person])
        await session.flush()
        bridge = CollaborationBridge(
            type="slack",
            display_name="Slack",
            client_id=bridge_client.id,
            status="active",
        )
        session.add(bridge)
        await session.flush()
        session.add(
            ExternalUser(
                bridge_id=bridge.id,
                external_user_id="U1",
                external_username="alice",
                client_id=person.id,
            )
        )
        session.add(
            Room(
                transport_room_id=f"!limits-{uuid.uuid4().hex[:8]}:test",
                name="limits",
                description="limits",
                bridge_id=bridge.id,
                external_channel_id="C1",
            )
        )
        await session.commit()
        return bridge.id, bridge.tenant_id


async def _core(
    session_factory: async_sessionmaker[AsyncSession], limits: InboundLimits
) -> CollaborationCore:
    bridge_id, tenant_id = await _bridge_with_one_person_and_room(session_factory)
    core = CollaborationCore.__new__(CollaborationCore)
    core._bridge_id = bridge_id
    core._bridge_tenant_id = tenant_id
    core._session_factory = session_factory
    core._external_user_store = ExternalUserStore()
    core._room_store = RoomStore()
    core._human_actors = {}
    core._provisioning_channels = set()
    core._agent_store = SimpleNamespace(get_by_name=AsyncMock(return_value=None))  # type: ignore[assignment]
    core._adopt_human_actor = AsyncMock(return_value=None)  # type: ignore[method-assign]
    core._adopt_existing_room = AsyncMock(return_value=None)  # type: ignore[method-assign]
    core.set_inbound_limits(limits)
    return core


async def test_a_new_person_past_the_people_limit_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    core = await _core(session_factory, _limits(people_max=1, auto_rooms_max=None))

    with pytest.raises(BridgeLimitReached, match="already knows 1 people"):
        await core._create_human_actor_locked("U2", "bob")


async def test_a_new_channel_past_the_room_limit_gets_no_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    core = await _core(session_factory, _limits(people_max=None, auto_rooms_max=1))

    with pytest.raises(BridgeLimitReached, match="already has 1 rooms"):
        await core._create_room_for_channel(
            channel_id="C2", channel_type="channel_public"
        )


async def test_a_message_the_limit_stops_is_told_to_its_sender() -> None:
    reached = BridgeLimitReached("at the limit")

    async def no(*_args: object, **_kwargs: object) -> bool:
        return False

    bridge = SimpleNamespace(
        _is_registered_agent=no,
        _already_handed_in=no,
        _handle_text_answer=AsyncMock(return_value=None),
        _channel_to_room={},
        _channel_locks={},
        _create_room_for_channel=AsyncMock(side_effect=reached),
        _tell_limit_reached=AsyncMock(),
    )
    msg = InboundMessage(
        channel_id="C2",
        channel_type="channel_public",
        sender_id="U1",
        sender_name="alice",
        content="hello",
        message_ref="post-1",
    )

    assert await CollaborationCore._handle_inbound_message(bridge, msg) is None
    bridge._tell_limit_reached.assert_awaited_once_with(msg, reached)

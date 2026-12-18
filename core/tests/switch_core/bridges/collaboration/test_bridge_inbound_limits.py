"""The limits an operator may set on what one chat bridge makes on its own:
the people it comes to know and the rooms it makes for channels. Both are off
unless set. Against real Postgres, so what is counted is what is there."""

from __future__ import annotations

import uuid
from functools import partial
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
from switch_core.bridges.collaboration.models import (
    InboundCommand,
    InboundMessage,
    InboundMessageEdited,
)
from switch_core.config import SwitchConfig
from switch_core.db.models import Client, CollaborationBridge, ExternalUser, Room
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.delivery.send_limits import SendRateLimited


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
    core._adapter = SimpleNamespace(  # type: ignore[assignment]
        adds_people_by_invitation=False, makes_rooms_for_unknown_channels=True
    )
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
    core._room_service = SimpleNamespace(  # type: ignore[assignment]
        room_for_channel_elsewhere=AsyncMock(return_value=None)
    )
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
        _adapter=SimpleNamespace(adds_people_by_invitation=False),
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


def _command(channel_type: str = "channel_public") -> InboundCommand:
    return InboundCommand(
        channel_id="C2",
        channel_type=channel_type,  # type: ignore[arg-type]
        sender_id="U9",
        sender_name="newcomer",
        command="list-agents",
        args="",
        message_ref="post-9",
    )


async def test_a_command_in_a_new_channel_past_the_room_limit_is_answered() -> None:
    reached = BridgeLimitReached("at the room limit")
    adapter = SimpleNamespace(
        answer_command=AsyncMock(), adds_people_by_invitation=False
    )
    bridge = SimpleNamespace(
        _adapter=adapter,
        _channel_to_room={},
        _channel_locks={},
        _create_room_for_channel=AsyncMock(side_effect=reached),
    )
    bridge._tell_command_limit_reached = partial(
        CollaborationCore._tell_command_limit_reached, bridge
    )
    cmd = _command()

    await CollaborationCore._handle_inbound_command(bridge, cmd)

    adapter.answer_command.assert_awaited_once_with(
        cmd, "🚫 Your `list-agents` command was not run. at the room limit"
    )


async def test_a_command_from_a_new_person_past_the_people_limit_is_answered() -> None:
    reached = BridgeLimitReached("at the people limit")
    adapter = SimpleNamespace(
        answer_command=AsyncMock(), adds_people_by_invitation=False
    )
    bridge = SimpleNamespace(
        _adapter=adapter,
        _channel_to_room={"C2": ("room-2", "!room-2:s")},
        _ensure_human_in_room=AsyncMock(side_effect=reached),
    )
    bridge._tell_command_limit_reached = partial(
        CollaborationCore._tell_command_limit_reached, bridge
    )
    cmd = _command()

    await CollaborationCore._handle_inbound_command(bridge, cmd)

    adapter.answer_command.assert_awaited_once_with(
        cmd, "🚫 Your `list-agents` command was not run. at the people limit"
    )


def _lobby_bridge(reached: BridgeLimitReached) -> SimpleNamespace:
    async def no(*_args: object, **_kwargs: object) -> bool:
        return False

    adapter = SimpleNamespace(
        supports_directory_search=False,
        admin_message=AsyncMock(),
        answer_command=AsyncMock(),
        adds_people_by_invitation=False,
    )
    bridge = SimpleNamespace(
        _adapter=adapter,
        _is_registered_agent=no,
        ensure_external_user=AsyncMock(side_effect=reached),
        _buddy_dm_room=AsyncMock(),
    )
    bridge._remember_lobby_sender = partial(
        CollaborationCore._remember_lobby_sender, bridge
    )
    bridge._tell_command_limit_reached = partial(
        CollaborationCore._tell_command_limit_reached, bridge
    )
    return bridge


async def test_a_new_persons_direct_message_past_the_people_limit_is_answered() -> None:
    reached = BridgeLimitReached("at the people limit")
    bridge = _lobby_bridge(reached)
    msg = InboundMessage(
        channel_id="D1",
        channel_type="lobby",
        sender_id="U9",
        sender_name="newcomer",
        content="hello",
        message_ref="post-9",
    )

    assert await CollaborationCore._handle_inbound_message(bridge, msg) is None

    bridge._adapter.admin_message.assert_awaited_once_with(
        "D1", "🚫 at the people limit", "post-9"
    )
    bridge._buddy_dm_room.assert_not_awaited()


async def test_a_new_persons_direct_command_past_the_people_limit_is_answered() -> None:
    reached = BridgeLimitReached("at the people limit")
    bridge = _lobby_bridge(reached)
    cmd = _command(channel_type="lobby")

    await CollaborationCore._handle_inbound_command(bridge, cmd)

    bridge._adapter.answer_command.assert_awaited_once_with(
        cmd, "🚫 Your `list-agents` command was not run. at the people limit"
    )


def _edit_bridge() -> SimpleNamespace:
    return SimpleNamespace(
        _post_sender_notice=AsyncMock(),
        _adapter=SimpleNamespace(adds_people_by_invitation=False),
    )


def _edit() -> InboundMessageEdited:
    return InboundMessageEdited(
        channel_id="C1", message_ref="post-1", content="changed"
    )


def _paced(*, first: bool) -> SendRateLimited:
    return SendRateLimited(retry_after=1.0, burst=30, per_second=2.0, first=first)


_ROOM = SimpleNamespace(id="room-1", channel_type="channel_public")
_AUTHOR = SimpleNamespace(
    client_id="client-1", external_user_id="U1", external_username="alice"
)


async def test_an_edit_refused_for_pace_is_told_even_after_a_refused_message() -> None:
    bridge = _edit_bridge()
    actor = SimpleNamespace(edit_refusal_told=False)

    # The allowance already told this run's first refusal, to a message.
    for _ in range(2):
        await CollaborationCore._tell_edit_refused(
            bridge, _edit(), _ROOM, _AUTHOR, actor, _paced(first=False)
        )

    assert bridge._post_sender_notice.await_count == 1
    [notice] = bridge._post_sender_notice.await_args_list
    assert "Your edit was not applied" in notice.args[1]


async def test_an_edit_refused_after_a_message_got_through_is_told_again() -> None:
    bridge = _edit_bridge()
    actor = SimpleNamespace(
        edit_refusal_told=False,
        admit_message=lambda _authored, _room_id: None,
        transport_user_id="@alice:s",
    )
    await CollaborationCore._tell_edit_refused(
        bridge, _edit(), _ROOM, _AUTHOR, actor, _paced(first=False)
    )

    # A message of theirs is admitted: the allowance had room again.
    message_bridge = SimpleNamespace(
        _is_registered_agent=AsyncMock(return_value=False),
        _already_handed_in=AsyncMock(return_value=False),
        _handle_text_answer=AsyncMock(return_value=None),
        _channel_to_room={"C1": ("room-1", "!room-1:s")},
        _repair_placeholder_username=AsyncMock(),
        _ensure_human_in_room=AsyncMock(return_value=actor),
        _adapter=SimpleNamespace(
            translate_inbound=lambda content: content, adds_people_by_invitation=False
        ),
        _room_tenant=AsyncMock(side_effect=_Stop),
    )
    message = InboundMessage(
        channel_id="C1",
        channel_type="channel_public",
        sender_id="U1",
        sender_name="alice",
        content="hello",
        message_ref="post-2",
    )
    with pytest.raises(_Stop):
        await CollaborationCore._handle_inbound_message(message_bridge, message)
    assert actor.edit_refusal_told is False

    await CollaborationCore._tell_edit_refused(
        bridge, _edit(), _ROOM, _AUTHOR, actor, _paced(first=False)
    )
    assert bridge._post_sender_notice.await_count == 2


class _Stop(Exception):
    """Ends a message's handling once it is past its admission, which is all
    the test above is about."""

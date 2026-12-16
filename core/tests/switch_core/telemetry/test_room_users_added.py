"""`room_users_added` says how many people a bridged room gained, and is not
sent when it gained nobody."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Client, ClientRoom, CollaborationBridge, Room
from switch_core.db.stores.room_store import RoomStore
from switch_core.room_service import RoomService
from tests.telemetry_records import recording_telemetry


async def _bridged_room(session_factory: async_sessionmaker[AsyncSession]) -> str:
    suffix = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        bridge_client = Client(
            transport_user_id=f"@bridge-{suffix}:test", display_name="b", type="bridge"
        )
        session.add(bridge_client)
        await session.flush()
        bridge = CollaborationBridge(
            type="slack",
            display_name="Slack",
            client_id=bridge_client.id,
            status="active",
        )
        session.add(bridge)
        await session.flush()
        room = Room(
            transport_room_id=f"!{suffix}:test",
            name="room",
            description="",
            bridge_id=bridge.id,
            external_channel_id=f"C{suffix}",
        )
        session.add(room)
        await session.commit()
        return room.id


async def _join(
    session_factory: async_sessionmaker[AsyncSession], room_id: str, name: str
) -> None:
    """A person's client joining the room, as the bridge joins one."""
    async with session_factory() as session:
        person = Client(
            transport_user_id=f"@{name}-{uuid.uuid4().hex[:6]}:test",
            display_name=name,
            type="user",
        )
        session.add(person)
        await session.flush()
        session.add(ClientRoom(client_id=person.id, room_id=room_id))
        await session.commit()


def _service(
    session_factory: async_sessionmaker[AsyncSession],
    resolved: dict[str, str],
    already_in: frozenset[str] = frozenset(),
):  # type: ignore[no-untyped-def]
    telemetry, sink = recording_telemetry()

    async def ensure_users_in_room(
        room_id: str, transport_room_id: str, names: list[str]
    ) -> None:
        for name in names:
            if name not in already_in:
                await _join(session_factory, room_id, name)

    core = SimpleNamespace(
        resolve_external_user_id_map=AsyncMock(return_value=resolved),
        adapter=SimpleNamespace(
            add_users_to_channel=AsyncMock(return_value=[]),
            adds_people_by_invitation=False,
        ),
        ensure_users_in_room=ensure_users_in_room,
    )
    service = object.__new__(RoomService)
    service._session_factory = session_factory  # type: ignore[assignment]
    service._room_store = RoomStore()  # type: ignore[assignment]
    service._collab_lifecycle = SimpleNamespace(get=lambda bridge_id: core)  # type: ignore[assignment]
    service._telemetry = telemetry
    return service, sink


async def test_adding_nobody_reports_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _bridged_room(session_factory)
    service, sink = _service(session_factory, resolved={})

    assert await service.add_users_to_room(room_id, ["nobody"]) == ["nobody"]

    assert sink.events("room_users_added") == []


async def test_the_people_added_are_counted(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _bridged_room(session_factory)
    service, sink = _service(session_factory, resolved={"ann": "U1"})

    assert await service.add_users_to_room(room_id, ["ann", "nobody"]) == ["nobody"]

    assert sink.events("room_users_added") == [{"user_count": 1}]


async def test_a_room_no_messaging_app_carries_takes_workspace_members(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        room = Room(
            transport_room_id=f"!{uuid.uuid4().hex[:8]}:test",
            name="unbridged",
            description="",
        )
        session.add(room)
        await session.commit()
        room_id, tenant_id = room.id, room.tenant_id
    service, _ = _service(session_factory, resolved={})
    chats = SimpleNamespace(join_people=AsyncMock(return_value=["nobody"]))
    service.use_chats(chats)  # type: ignore[arg-type]

    assert await service.add_users_to_room(room_id, ["ann@example.com", "nobody"]) == [
        "nobody"
    ]

    chats.join_people.assert_awaited_once_with(
        tenant_id,
        room_id,
        user_names=["ann@example.com", "nobody"],
        user_ids=[],
        announce=True,
    )


async def test_someone_already_in_the_room_is_not_added_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room_id = await _bridged_room(session_factory)
    await _join(session_factory, room_id, "ann")
    service, sink = _service(
        session_factory, resolved={"ann": "U1"}, already_in=frozenset({"ann"})
    )

    assert await service.add_users_to_room(room_id, ["ann"]) == []

    assert sink.events("room_users_added") == []

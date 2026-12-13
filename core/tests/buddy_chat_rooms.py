"""A person's buddy chat, for tests of what unlinking the chat account does to
it: a direct room on a bridge, owned by the person, with their chat account in
it, and a `RoomService` whose bridges are told when such a room is let go."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from switch_core.bridges.collaboration.slack.adapter import SlackAdapter
from switch_core.bridges.collaboration.teams.adapter import TeamsAdapter
from switch_core.db.models import ClientRoom, Room
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.room_service import RoomService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from switch_core.bridges.collaboration.adapter import PlatformAdapter


class _Core:
    def __init__(self, unmapped: list[str]) -> None:
        self._unmapped = unmapped

    def remove_room_mapping(self, room_id: str, _transport_room_id: str) -> None:
        self._unmapped.append(room_id)


class BuddyChatBridges:
    """The bridges a `RoomService` drives: Slack, whose direct chats with the
    app are buddy chats, and Teams, whose are not. Records the rooms the local
    bridge stopped carrying and the bridges every process was told to reload."""

    def __init__(self) -> None:
        self.unmapped: list[str] = []
        self.changed: list[str] = []

    def adapter_class(self, bridge_type: str) -> type[PlatformAdapter] | None:
        adapters: dict[str, type[PlatformAdapter]] = {
            "slack": SlackAdapter,
            "teams": TeamsAdapter,
        }
        return adapters.get(bridge_type)

    def get(self, _bridge_id: str) -> _Core:
        return _Core(self.unmapped)

    def rooms_changed(self, bridge_id: str) -> None:
        self.changed.append(bridge_id)


class _RoomCache:
    def invalidate(self, *_: Any) -> None:
        return None

    def invalidate_agent(self, *_: Any) -> None:
        return None


def room_service(
    session_factory: async_sessionmaker[AsyncSession], bridges: BuddyChatBridges
) -> RoomService:
    unused: Any = object()
    return RoomService(
        provisioning=unused,
        room_store=RoomStore(),
        agent_store=unused,
        client_lifecycle=unused,
        collab_lifecycle=bridges,  # type: ignore[arg-type]
        collab_bridge_store=CollaborationBridgeStore(),
        resource_service=unused,
        session_factory=session_factory,
        room_cache=_RoomCache(),  # type: ignore[arg-type]
    )


async def chat_room(
    session: AsyncSession,
    *,
    bridge_id: str,
    owner_id: str,
    chat_client_id: str,
    channel_type: str,
) -> str:
    """A room on `bridge_id` owned by `owner_id`, with the chat account whose
    client is `chat_client_id` in it."""
    room = Room(
        transport_room_id=f"!chat-{uuid.uuid4().hex[:8]}:test",
        name="chat",
        description="",
        bridge_id=bridge_id,
        channel_type=channel_type,
        external_channel_id=f"D-{uuid.uuid4().hex[:8]}",
        owner_id=owner_id,
        read_visibility="private",
        write_visibility="private",
    )
    session.add(room)
    await session.flush()
    session.add(ClientRoom(client_id=chat_client_id, room_id=room.id))
    await session.flush()
    return room.id


async def bridge_of(session: AsyncSession, room_id: str) -> str | None:
    room = await session.get(Room, room_id)
    assert room is not None
    await session.refresh(room)
    return room.bridge_id

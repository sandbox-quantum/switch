"""A room follows its channel when the platform reissues the channel's id.

Telegram gives a group a brand new chat id the moment it becomes a supergroup,
which promoting a bot or adding members is enough to trigger. Left alone, the
room stays bound to an id nothing arrives from again while sends keep working —
the platform forwards those — so the bridge looks alive and is deaf. These tests
pin the re-point, and the two cases where it must refuse rather than guess.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore

OLD_ID = "-4912345678"
NEW_ID = "-1009876543210"


class _Adapter:
    def __init__(self) -> None:
        self.notices: list[tuple[str, str]] = []

    async def admin_message(self, channel_id: str, content: str, *a: Any) -> str:
        self.notices.append((channel_id, content))
        return f"{channel_id}:1"


class _RoomStore:
    """Rooms keyed by external channel id, and the re-points asked for."""

    def __init__(self, rooms: dict[str, SimpleNamespace]) -> None:
        self._rooms = rooms
        self.repoints: list[tuple[str, str]] = []

    async def get_by_external_channel(
        self, session: Any, bridge_id: str, external_channel_id: str
    ) -> SimpleNamespace | None:
        return self._rooms.get(external_channel_id)

    async def update_external_channel(
        self, session: Any, room_id: str, external_channel_id: str
    ) -> None:
        self.repoints.append((room_id, external_channel_id))


class _Session:
    async def commit(self) -> None:
        return None

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


def _make_bridge(rooms: dict[str, SimpleNamespace]) -> CollaborationCore:
    bridge = CollaborationCore.__new__(CollaborationCore)
    bridge._bridge_id = "bridge-1"
    bridge._bridge_tenant_id = "tenant-1"
    bridge._room_tenants = {}
    bridge._channel_locks = {}
    bridge._channel_to_room = {}
    bridge._room_to_channel = {}
    bridge._mapping_stamps = 0
    bridge._mapping_stamped = {}
    bridge._reloaded_stamp = 0
    bridge._adapter = _Adapter()  # type: ignore[assignment]
    bridge._room_store = _RoomStore(rooms)  # type: ignore[assignment]
    bridge._session_factory = _Session  # type: ignore[assignment]
    return bridge


def _room(room_id: str = "room-uuid") -> SimpleNamespace:
    return SimpleNamespace(
        id=room_id, tenant_id="tenant-1", transport_room_id=f"!{room_id}:switch.local"
    )


def test_the_handler_is_installed_before_the_adapter_starts() -> None:
    # Both halves are tested apart from each other, so without this the line
    # that connects them could be deleted and every other test would pass —
    # and the adapter would report a migration into a handler that is None.
    installed: list[Any] = []
    started: list[str] = []

    class _Adapter:
        def set_linked_member_check(self, check: Any) -> None:
            return None

        def set_channel_migration_handler(self, handler: Any) -> None:
            installed.append(handler)

        def set_channel_type_handler(self, handler: Any) -> None:
            return None

        def set_channel_rename_handler(self, handler: Any) -> None:
            pass

        def set_user_left_handler(self, handler: Any) -> None:
            pass

        def set_member_sync_hooks(self, **hooks: Any) -> None:
            pass

        def set_agent_presentation_resolver(self, resolver: Any) -> None:
            # Not what this test is about; present so the stub satisfies what
            # `start` installs on its adapter.
            return None

        def set_interaction_handler(self, handler: Any) -> None:
            return None

        def set_takeback_handlers(self, **handlers: Any) -> None:
            return None

        def set_reaction_handler(self, handler: Any) -> None:
            return None

        def set_post_refused_handler(self, handler: Any) -> None:
            return None

        async def start(self, **kwargs: Any) -> None:
            started.append("started")
            assert installed, "the handler must be installed before start()"

    bridge = _make_bridge({})
    bridge._adapter = _Adapter()  # type: ignore[assignment]

    async def _noop() -> None:
        return None

    bridge._load_channel_map = _noop  # type: ignore[assignment,method-assign]
    bridge._load_existing_human_actors = _noop  # type: ignore[assignment,method-assign]
    bridge._ensure_channel_captures = _noop  # type: ignore[assignment,method-assign]
    bridge._refresh_channel_types = _noop  # type: ignore[assignment,method-assign]
    bridge._create_agent_identities = _noop  # type: ignore[assignment,method-assign]
    bridge._identity_task = None
    bridge._member_sync_tasks = set()
    bridge._member_sync_pending = {}
    bridge._member_sync_everything = False
    bridge._member_sync_running = False

    asyncio.run(CollaborationCore.start(bridge))

    assert started == ["started"]
    assert installed == [bridge._handle_channel_migrated]


def test_the_room_moves_onto_the_new_channel_id() -> None:
    room = _room()
    bridge = _make_bridge({OLD_ID: room})
    bridge._channel_to_room[OLD_ID] = (room.id, room.transport_room_id)
    bridge._room_to_channel[(room.id, room.transport_room_id)] = OLD_ID

    asyncio.run(CollaborationCore._handle_channel_migrated(bridge, OLD_ID, NEW_ID))

    store: Any = bridge._room_store
    assert store.repoints == [(room.id, NEW_ID)]
    # The in-memory routing table is what inbound traffic is matched against,
    # so a committed row alone would not fix anything until the next restart.
    assert bridge._channel_to_room == {NEW_ID: (room.id, room.transport_room_id)}
    assert bridge._room_to_channel == {(room.id, room.transport_room_id): NEW_ID}


def test_the_chat_is_told_its_room_followed_it() -> None:
    room = _room()
    bridge = _make_bridge({OLD_ID: room})

    asyncio.run(CollaborationCore._handle_channel_migrated(bridge, OLD_ID, NEW_ID))

    adapter: Any = bridge._adapter
    assert [channel for channel, _ in adapter.notices] == [NEW_ID]


def test_a_migration_of_an_unbridged_channel_is_a_no_op() -> None:
    bridge = _make_bridge({})

    asyncio.run(CollaborationCore._handle_channel_migrated(bridge, OLD_ID, NEW_ID))

    store: Any = bridge._room_store
    adapter: Any = bridge._adapter
    assert store.repoints == []
    assert adapter.notices == []


def test_a_new_id_another_room_already_holds_is_refused() -> None:
    # The unique index on (bridge, external channel) would reject the update
    # anyway. Refusing loudly beats leaving two rooms that both look right when
    # one of them is bound to a dead id.
    old_room = _room("room-old")
    occupant = _room("room-new")
    bridge = _make_bridge({OLD_ID: old_room, NEW_ID: occupant})

    asyncio.run(CollaborationCore._handle_channel_migrated(bridge, OLD_ID, NEW_ID))

    store: Any = bridge._room_store
    adapter: Any = bridge._adapter
    assert store.repoints == []
    assert adapter.notices == []

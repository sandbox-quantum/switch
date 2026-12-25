from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.addressing import owner_and_owner_agents_policy
from switch_core.bridges.agent.protocol.agent_connections import AgentConnectionRegistry
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.agent.protocol.types import AgentStatus
from switch_core.room_policy import RoomPermissionError


class _FakeSession:
    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def commit(self) -> None:
        return None

    async def get(self, model: Any, key: str) -> Any:
        return None  # The owner's user row: not an admin.


def _session_factory() -> _FakeSession:
    return _FakeSession()


class _FakeRoomStore:
    def __init__(
        self,
        rooms: dict[str, Any],
        agent_ids: list[str],
        client_ids: list[str],
        member_users: list[tuple[str, str]] | None = None,
    ) -> None:
        self._rooms = rooms
        self._agent_ids = agent_ids
        self._client_ids = client_ids
        self._member_users = member_users or []
        self.update_calls: list[dict[str, Any]] = []
        # Users taking part in every room, and the room admins among them.
        self.involved: set[str] = set()
        self.room_admins: set[str] = set()

    async def get(self, session: Any, room_id: str) -> Any:
        return self._rooms.get(room_id)

    async def involved_room_ids(
        self, session: Any, user_id: str, room_ids: list[str]
    ) -> set[str]:
        return set(room_ids) if user_id in self.involved else set()

    async def admin_room_ids(
        self, session: Any, user_id: str, room_ids: list[str]
    ) -> set[str]:
        return set(room_ids) if user_id in self.room_admins else set()

    async def get_agent_ids(self, session: Any, room_id: str) -> list[str]:
        return list(self._agent_ids)

    async def get_with_membership(
        self, session: Any, room_id: str, agent_id: str
    ) -> Any:
        room = await self.get(session, room_id)
        if room is None:
            return None
        return room, agent_id in await self.get_agent_ids(session, room_id)

    async def get_client_ids(self, session: Any, room_id: str) -> list[str]:
        return list(self._client_ids)

    async def member_users_by_room(
        self, session: Any, room_ids: Any
    ) -> dict[str, list[tuple[str, str]]]:
        return {
            room_id: list(self._member_users)
            for room_id in room_ids
            if self._member_users
        }

    async def get_join_event_listeners(self, session: Any, room_id: str) -> list[str]:
        return []

    async def agent_settings_in_room(
        self, session: Any, room_id: str
    ) -> dict[str, dict]:
        return {}

    async def list_aliases(self, session: Any, room_id: str) -> dict[str, str]:
        return {}

    async def update_fields(
        self,
        session: Any,
        room_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
        admin_mode: bool | None = None,
        agent_activity: str | None = None,
        agent_greetings: bool | None = None,
    ) -> None:
        self.update_calls.append(
            {
                "room_id": room_id,
                "name": name,
                "description": description,
                "instructions": instructions,
                "admin_mode": admin_mode,
                "agent_activity": agent_activity,
                "agent_greetings": agent_greetings,
            }
        )
        room = self._rooms[room_id]
        if agent_activity is not None:
            room.metadata_ = {
                **(room.metadata_ or {}),
                "agent_activity": agent_activity,
            }
        if agent_greetings is False:
            room.metadata_ = {**(room.metadata_ or {}), "agent_greetings": False}
        if name is not None:
            room.name = name
        if description is not None:
            room.description = description
        if instructions is not None:
            room.instructions = instructions
        if admin_mode is not None:
            room.admin_mode = admin_mode

    async def set_archived(self, session: Any, room_id: str, archived: bool) -> None:
        room = self._rooms[room_id]
        room.archived_at = "2026-06-02T12:00:00+00:00" if archived else None


class _FakeAgentStore:
    def __init__(self, agents: dict[str, Any]) -> None:
        self._agents = agents

    async def get(self, session: Any, agent_id: str) -> Any:
        agent = self._agents.get(agent_id)
        if agent is not None and not hasattr(agent, "addressing_policy"):
            # Takes requests from its owner and their agents only, so it acts
            # with its owner's rights on the room.
            agent.addressing_policy = _OWNERS_ONLY
        return agent


_OWNERS_ONLY = owner_and_owner_agents_policy().model_dump()


class _FakeBridgeStore:
    def __init__(self, bridges: dict[str, Any]) -> None:
        self._bridges = bridges

    async def get(self, session: Any, bridge_id: str) -> Any:
        return self._bridges.get(bridge_id)


class _FakeExternalUserStore:
    def __init__(self, by_bridge: dict[str, list[Any]]) -> None:
        self._by_bridge = by_bridge

    async def get_by_bridge(self, session: Any, bridge_id: str) -> list[Any]:
        return list(self._by_bridge.get(bridge_id, []))


def _room(**overrides: Any) -> SimpleNamespace:
    base = {
        "id": "room-1",
        "name": "Feature room",
        "description": "Work on the feature",
        "transport_room_id": "!abc:switch.local",
        "channel_type": "channel_private",
        "admin_mode": False,
        "instructions": "Be excellent",
        "created_at": "2026-05-29T00:00:00+00:00",
        "bridge_id": None,
        "external_channel_id": None,
        "owner_id": None,
        "group_id": None,
        "read_visibility": "public",
        "write_visibility": "public",
        "archived_at": None,
        "frozen_at": None,
        "metadata_": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _build_service(
    *,
    room: SimpleNamespace,
    agent_ids: list[str],
    client_ids: list[str] | None = None,
    member_users: list[tuple[str, str]] | None = None,
    agents: dict[str, Any] | None = None,
    bridges: dict[str, Any] | None = None,
    ext_users: dict[str, list[Any]] | None = None,
    statuses: dict[str, AgentStatus] | None = None,
    roles: list[dict[str, Any]] | None = None,
    channel_adapter: Any = None,
) -> AgentCore:
    svc = object.__new__(AgentCore)
    # Presence unions the heartbeat rows with the live connections
    # (CHOO-1857); an empty registry means "rows only".
    svc.connections = AgentConnectionRegistry()
    svc.session_factory = _session_factory  # type: ignore[assignment]
    svc.room_store = _FakeRoomStore(
        {room.id: room}, agent_ids, client_ids or [], member_users
    )  # type: ignore[assignment]
    svc.agent_store = _FakeAgentStore(agents or {})  # type: ignore[assignment]
    svc.bridge_store = _FakeBridgeStore(bridges or {})  # type: ignore[assignment]
    svc.external_user_store = _FakeExternalUserStore(ext_users or {})  # type: ignore[assignment]
    svc.collab_lifecycle = SimpleNamespace(
        get_adapter=lambda bridge_id: channel_adapter
    )  # type: ignore[assignment]

    resolved = statuses or {aid: AgentStatus.NO_SESSION for aid in agent_ids}

    async def _fake_statuses(room_id: str, ids: list[str]) -> dict[str, AgentStatus]:
        return {aid: resolved[aid] for aid in ids if aid in resolved}

    svc.get_agent_statuses_by_ids = _fake_statuses  # type: ignore[assignment]

    resolved_roles = roles or []

    async def _fake_roles(agent_id: str, room_id: str) -> list[dict[str, Any]]:
        return resolved_roles

    svc.list_room_roles = _fake_roles  # type: ignore[assignment]

    async def _no_items(agent_id: str, room_id: str) -> dict[str, Any]:
        return {"items": [], "item_types": []}

    svc.list_room_items = _no_items  # type: ignore[assignment]

    # Archiving goes through RoomService rather than straight at the store, so
    # that an agent's archive is reported like any other. This stand-in keeps
    # the fake store as the thing under test.
    class _RoomServiceStub:
        async def set_room_archived(
            self, room_id: str, archived: bool, *, acting_user_id: str | None
        ) -> None:
            async with _session_factory() as session:
                await svc.room_store.set_archived(session, room_id, archived)

    svc.room_service = _RoomServiceStub()  # type: ignore[assignment]
    return svc


class TestGetRoomDetail:
    async def test_returns_full_detail_for_member(self) -> None:
        room = _room()
        svc = _build_service(
            room=room,
            agent_ids=["agent-1", "agent-2"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice"),
                "agent-2": SimpleNamespace(name="moderator"),
            },
            statuses={
                "agent-1": AgentStatus.LIVE,
                "agent-2": AgentStatus.NO_SESSION,
            },
        )

        detail = await svc.get_room_detail("agent-1", "room-1")

        assert detail.id == "room-1"
        assert detail.name == "Feature room"
        assert detail.description == "Work on the feature"
        assert detail.channel_type == "channel_private"
        assert detail.admin_mode is False
        assert detail.instructions == "Be excellent"
        assert detail.transport_room_id == "!abc:switch.local"
        assert detail.created_at == "2026-05-29T00:00:00+00:00"
        assert detail.bridge_id is None
        assert detail.bridge_display_name is None
        assert detail.external_channel_id is None
        assert detail.agent_names == ["claude-code.alice", "moderator"]
        # Statuses are keyed by agent name, not id, for agent-facing use.
        assert detail.agent_statuses == {
            "claude-code.alice": "live",
            "moderator": "no_session",
        }
        assert detail.connected_user_names == []
        assert detail.roles == []

    async def test_includes_roles_mirroring_list_roles(self) -> None:
        room = _room()
        roles = [
            {
                "name": "manager",
                "exclusive": True,
                "instructions_preview": "Coordinate the work",
                "held_by": [
                    {
                        "name": "claude-code.alice",
                        "present_here": True,
                        "session_room": None,
                    }
                ],
                "assumable_by_me": False,
            },
            {
                "name": "worker",
                "exclusive": False,
                "instructions_preview": "Do the work",
                "held_by": [],
                "assumable_by_me": True,
            },
        ]
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={"agent-1": SimpleNamespace(name="claude-code.alice")},
            roles=roles,
        )

        detail = await svc.get_room_detail("agent-1", "room-1")

        assert detail.roles == roles

    async def test_raises_permission_error_for_non_member(self) -> None:
        room = _room()
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id=None)
            },
        )

        with pytest.raises(PermissionError):
            await svc.get_room_detail("intruder", "room-1")

    async def test_includes_bridge_and_connected_users(self) -> None:
        room = _room(bridge_id="bridge-1", external_channel_id="C123")
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            client_ids=["client-a", "client-b", "client-unknown"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id=None)
            },
            bridges={"bridge-1": SimpleNamespace(display_name="Mattermost")},
            ext_users={
                "bridge-1": [
                    SimpleNamespace(client_id="client-b", external_username="zara"),
                    SimpleNamespace(client_id="client-a", external_username="louisa"),
                ]
            },
        )

        detail = await svc.get_room_detail("agent-1", "room-1")

        assert detail.bridge_id == "bridge-1"
        assert detail.bridge_display_name == "Mattermost"
        assert detail.external_channel_id == "C123"
        # Sorted by name; the client with no matching external user is dropped.
        assert detail.connected_user_names == ["louisa", "zara"]

    async def test_a_console_chat_names_its_members(self) -> None:
        room = _room(metadata_={"chat_operation_id": "op-1"})
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            client_ids=["member-ada", "member-bob", "agent-client"],
            member_users=[("user-ada", "ada"), ("user-bob", "bob")],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id=None)
            },
        )

        detail = await svc.get_room_detail("agent-1", "room-1")

        # The chat has no messaging app, so its people are its members.
        assert detail.connected_user_names == ["ada", "bob"]

    async def test_a_console_chat_on_an_app_names_the_accounts_there(self) -> None:
        room = _room(
            bridge_id="bridge-1",
            external_channel_id="D123",
            metadata_={"chat_operation_id": "op-1"},
        )
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            client_ids=["client-a"],
            member_users=[("user-ada", "ada")],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id=None)
            },
            bridges={"bridge-1": SimpleNamespace(display_name="Slack")},
            ext_users={
                "bridge-1": [
                    SimpleNamespace(client_id="client-a", external_username="ada.l")
                ]
            },
        )

        detail = await svc.get_room_detail("agent-1", "room-1")

        assert detail.connected_user_names == ["ada.l"]

    async def test_a_room_on_no_messaging_app_names_its_members_whoever_made_it(
        self,
    ) -> None:
        svc = _build_service(
            room=_room(),
            agent_ids=["agent-1"],
            member_users=[("user-ada", "ada")],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id=None)
            },
        )

        detail = await svc.get_room_detail("agent-1", "room-1")

        # Not a Console chat, but on no messaging app: its people are members.
        assert detail.connected_user_names == ["ada"]


class TestUpdateRoom:
    async def test_only_provided_fields_are_passed_through(self) -> None:
        room = _room(owner_id="u-alice")
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id="u-alice")
            },
        )

        detail = await svc.update_room(
            "agent-1",
            "room-1",
            name="Renamed room",
            description="New description",
        )

        store = svc.room_store
        assert isinstance(store, _FakeRoomStore)
        assert store.update_calls == [
            {
                "room_id": "room-1",
                "name": "Renamed room",
                "description": "New description",
                "instructions": None,
                "admin_mode": None,
                "agent_activity": None,
                "agent_greetings": None,
            }
        ]
        # Returns the refreshed full detail reflecting the change.
        assert detail.name == "Renamed room"
        assert detail.description == "New description"
        # Untouched fields are preserved.
        assert detail.instructions == "Be excellent"
        assert detail.admin_mode is False
        assert detail.agent_activity == "all"
        assert detail.agent_greetings is True

    async def test_the_rooms_owner_turns_its_agents_greetings_off(self) -> None:
        room = _room(owner_id="u-alice")
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id="u-alice")
            },
        )

        detail = await svc.update_room("agent-1", "room-1", agent_greetings=False)

        assert detail.agent_greetings is False
        assert room.metadata_ == {"agent_greetings": False}

    async def test_the_rooms_owner_sets_how_much_activity_it_shows(self) -> None:
        room = _room(owner_id="u-alice")
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id="u-alice")
            },
        )

        detail = await svc.update_room("agent-1", "room-1", agent_activity="status")

        assert detail.agent_activity == "status"
        assert room.metadata_ == {"agent_activity": "status"}

    async def test_an_unknown_activity_setting_is_refused(self) -> None:
        room = _room(owner_id="u-alice")
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id="u-alice")
            },
        )

        with pytest.raises(ValueError, match="agent_activity must be"):
            await svc.update_room("agent-1", "room-1", agent_activity="none")  # type: ignore[arg-type]
        assert room.metadata_ is None

    async def test_raises_permission_error_for_non_member(self) -> None:
        room = _room()
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id=None)
            },
        )

        with pytest.raises(PermissionError):
            await svc.update_room("intruder", "room-1", name="Hijacked")

        # No write should have happened.
        store = svc.room_store
        assert isinstance(store, _FakeRoomStore)
        assert store.update_calls == []

    async def test_refuses_an_agent_whose_owner_does_not_own_the_room(self) -> None:
        room = _room(owner_id="u-alice")
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.bob", owner_id="u-bob")
            },
        )

        with pytest.raises(
            RoomPermissionError, match="owner or a room admin can change"
        ):
            await svc.update_room("agent-1", "room-1", name="Hijacked")

        store = svc.room_store
        assert isinstance(store, _FakeRoomStore)
        assert store.update_calls == []

    async def test_an_agent_of_a_room_admin_changes_the_room(self) -> None:
        room = _room(owner_id="u-alice")
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.bob", owner_id="u-bob")
            },
        )
        store = svc.room_store
        assert isinstance(store, _FakeRoomStore)
        store.involved.add("u-bob")
        store.room_admins.add("u-bob")

        await svc.update_room("agent-1", "room-1", name="Renamed by Bob")

        assert store.update_calls

    async def test_an_agent_of_someone_in_the_room_is_still_refused(self) -> None:
        room = _room(owner_id="u-alice")
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.bob", owner_id="u-bob")
            },
        )
        store = svc.room_store
        assert isinstance(store, _FakeRoomStore)
        store.involved.add("u-bob")

        with pytest.raises(RoomPermissionError):
            await svc.update_room("agent-1", "room-1", name="Hijacked")
        assert store.update_calls == []

    @pytest.mark.parametrize(
        "change",
        [
            {"channel_type": "channel_private"},
            {"external_channel_id": "C999"},
            {"agent_activity": "status"},
            {},
        ],
    )
    async def test_any_other_change_needs_the_rooms_owner(
        self, change: dict[str, str]
    ) -> None:
        """Only a call that changes nothing but aliases skips the owner check,
        so a parameter the check doesn't list fails closed."""
        room = _room(owner_id="u-alice")
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.bob", owner_id="u-bob")
            },
        )

        with pytest.raises(RoomPermissionError):
            await svc.update_room("agent-1", "room-1", **change)  # type: ignore[arg-type]


class TestSetRoomArchived:
    async def test_archive_then_unarchive_reflected_in_detail(self) -> None:
        room = _room(owner_id="u-alice")
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id="u-alice")
            },
        )

        detail = await svc.set_room_archived("agent-1", "room-1", True)
        assert detail.archived is True
        assert room.archived_at is not None

        detail = await svc.set_room_archived("agent-1", "room-1", False)
        assert detail.archived is False
        assert room.archived_at is None

    async def test_raises_permission_error_for_non_member(self) -> None:
        room = _room()
        svc = _build_service(
            room=room,
            agent_ids=["agent-1"],
            agents={
                "agent-1": SimpleNamespace(name="claude-code.alice", owner_id=None)
            },
        )

        with pytest.raises(PermissionError):
            await svc.set_room_archived("intruder", "room-1", True)

        # The room must not have been archived.
        assert room.archived_at is None


class _ChannelAdapter:
    def __init__(self, url: str | None, web_url: str | None = None) -> None:
        self.url = url
        self._web_url = web_url

    async def channel_deeplink(self, external_channel_id: str) -> str | None:
        return self.url

    async def channel_web_url(self, external_channel_id: str) -> str | None:
        if self._web_url is not None:
            return self._web_url
        return (
            self.url
            if self.url is not None and self.url.startswith("https://")
            else None
        )


@pytest.mark.parametrize(
    ("url", "web_url", "expected"),
    [
        ("https://discord.com/channels/1/2", None, "https://discord.com/channels/1/2"),
        ("slack://channel?team=T&id=C", None, None),
        (
            "slack://channel?team=T&id=C",
            "https://app.slack.com/client/T/C",
            "https://app.slack.com/client/T/C",
        ),
        (None, None, None),
    ],
)
async def test_a_channel_link_is_given_only_as_a_web_address(
    url: str | None, web_url: str | None, expected: str | None
) -> None:
    """Buddy ends a setup with this link, so only one a chat message can open."""
    room = _room(bridge_id="bridge-1", external_channel_id="C1")
    svc = _build_service(
        room=room,
        agent_ids=["agent-1"],
        channel_adapter=_ChannelAdapter(url, web_url=web_url),
    )

    detail = await svc.get_room_detail("agent-1", "room-1")

    assert detail.channel_url == expected

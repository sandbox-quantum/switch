from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.authz import Principal
from switch_core.bridges.agent.protocol.agent_connections import AgentConnectionRegistry
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.collaboration.adapter import PlatformAdapter
from switch_core.bridges.collaboration.mattermost.adapter import MattermostAdapter
from switch_core.bridges.collaboration.slack.adapter import SlackAdapter
from switch_core.tenant_context import tenant_scope


class _FakeSession:
    committed = False

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def commit(self) -> None:
        self.committed = True


class _FakeRoomStore:
    def __init__(self) -> None:
        self.room = SimpleNamespace(bridge_id=None, external_channel_id=None)
        self.linked: list[str] = []

    async def update_fields(self, session: Any, room_id: str, **kwargs: Any) -> None:
        return None

    async def get(self, session: Any, room_id: str) -> Any:
        return self.room

    async def set_created_channel_name(
        self, session: Any, room_id: str, channel_name: str
    ) -> None:
        self.linked.append(channel_name)


class _FakeBridgeStore:
    def __init__(self, found: bool, *, tenant_id: str | None = None) -> None:
        self._found = found
        self._tenant_id = tenant_id

    async def get(self, session: Any, bridge_id: str) -> Any:
        if not self._found:
            return None
        if self._tenant_id is not None:
            return SimpleNamespace(id=bridge_id, tenant_id=self._tenant_id)
        return SimpleNamespace(id=bridge_id, type="platform")


class _FakeRoomService:
    def __init__(self) -> None:
        self.change_bridge_calls: list[dict[str, Any]] = []

    async def change_bridge(
        self,
        room_id: str,
        *,
        bridge_id: str,
        channel_type: str | None,
        external_channel_id: str | None,
        acting_user_id: str | None,
        acting_is_operator: bool,
    ) -> None:
        self.change_bridge_calls.append(
            {
                "room_id": room_id,
                "bridge_id": bridge_id,
                "channel_type": channel_type,
                "external_channel_id": external_channel_id,
                "acting_user_id": acting_user_id,
                "acting_is_operator": acting_is_operator,
            }
        )


def _build_service(*, bridge_found: bool = True) -> tuple[AgentCore, _FakeRoomService]:
    room_service = _FakeRoomService()
    svc = object.__new__(AgentCore)
    # Presence unions the heartbeat rows with the live connections
    # (CHOO-1857); an empty registry means "rows only".
    svc.connections = AgentConnectionRegistry()
    svc.session_factory = lambda: _FakeSession()  # type: ignore[assignment]
    svc.room_store = _FakeRoomStore()  # type: ignore[assignment]
    svc.bridge_store = _FakeBridgeStore(bridge_found)  # type: ignore[assignment]
    svc.room_service = room_service  # type: ignore[assignment]

    async def _no_member(agent_id: str, room_id: str) -> Any:
        return SimpleNamespace(id=room_id)

    async def _no_action(
        session: Any, agent_id: str, room_id: str, action: str
    ) -> None:
        return None

    async def _detail(agent_id: str, room_id: str) -> Any:
        return SimpleNamespace(room_id=room_id)

    async def _acting(session: Any, agent_id: str) -> Any:
        return SimpleNamespace(id=agent_id), Principal(
            "owner-1", is_admin=False, is_operator=False
        )

    svc.require_room_member = _no_member  # type: ignore[assignment]
    svc._resolve_acting_identity = _acting  # type: ignore[method-assign]
    svc._require_room_action = _no_action  # type: ignore[assignment]
    svc.get_room_detail = _detail  # type: ignore[assignment]
    return svc, room_service


class TestUpdateRoomBridge:
    async def test_no_bridge_id_skips_change_bridge(self) -> None:
        svc, room_service = _build_service()

        await svc.update_room("agent-1", "room-1", name="Renamed")

        assert room_service.change_bridge_calls == []

    async def test_bridge_id_triggers_move(self) -> None:
        svc, room_service = _build_service()

        await svc.update_room(
            "agent-1",
            "room-1",
            bridge_id="bridge-new",
            channel_type="channel_private",
        )

        assert room_service.change_bridge_calls == [
            {
                "room_id": "room-1",
                "bridge_id": "bridge-new",
                "channel_type": "channel_private",
                "external_channel_id": None,
                "acting_user_id": "owner-1",
                "acting_is_operator": False,
            }
        ]

    async def test_unknown_bridge_raises_before_move(self) -> None:
        svc, room_service = _build_service(bridge_found=False)

        with pytest.raises(ValueError, match="Bridge not found"):
            await svc.update_room("agent-1", "room-1", bridge_id="nope")

        assert room_service.change_bridge_calls == []

    async def test_foreign_tenant_bridge_raises_before_move(self) -> None:
        svc, room_service = _build_service(bridge_found=True)
        svc.bridge_store = _FakeBridgeStore(True, tenant_id="tenant-b")  # type: ignore[assignment]

        with (
            tenant_scope("tenant-a"),
            pytest.raises(ValueError, match="Bridge not found"),
        ):
            await svc.update_room("agent-1", "room-1", bridge_id="bridge-b")

        assert room_service.change_bridge_calls == []

    async def test_invalid_channel_type_raises_before_move(self) -> None:
        svc, room_service = _build_service()

        with pytest.raises(ValueError, match="channel_type must be"):
            await svc.update_room(
                "agent-1", "room-1", bridge_id="bridge-new", channel_type="bogus"
            )

        assert room_service.change_bridge_calls == []

    async def test_binding_an_existing_channel_acts_as_the_agents_owner(
        self,
    ) -> None:
        """Whether a private channel may be bound is judged for the person the
        agent acts for, not the agent."""
        svc, room_service = _build_service()

        await svc.update_room(
            "agent-1",
            "room-1",
            bridge_id="bridge-new",
            external_channel_id="C-PRIVATE",
        )

        assert room_service.change_bridge_calls == [
            {
                "room_id": "room-1",
                "bridge_id": "bridge-new",
                "channel_type": None,
                "external_channel_id": "C-PRIVATE",
                "acting_user_id": "owner-1",
                "acting_is_operator": False,
            }
        ]


class TestUpdateRoomTitlesItsChannel:
    def _bridged(
        self,
        *,
        platform: type[PlatformAdapter] = MattermostAdapter,
        channel_type: str = "channel_private",
        refusal: Exception | None = None,
        running: bool = True,
    ) -> tuple[Any, _FakeSession, list[tuple[str, str]]]:
        svc: Any = _build_service()[0]
        svc.room_store.room = SimpleNamespace(
            bridge_id="bridge-1",
            external_channel_id="chan-1",
            channel_type=channel_type,
        )
        session = _FakeSession()
        svc.session_factory = lambda: session
        titled: list[tuple[str, str]] = []

        async def _title(channel_id: str, title: str) -> str:
            if refusal is not None:
                raise refusal
            titled.append((channel_id, title))
            return title[:64]

        bridge = SimpleNamespace(adapter=SimpleNamespace(set_channel_title=_title))
        svc.collab_lifecycle = SimpleNamespace(
            get=lambda bridge_id: bridge if running else None,
            adapter_class=lambda bridge_type: platform,
        )
        return svc, session, titled

    @pytest.mark.parametrize("blank", ["", "   "])
    async def test_a_blank_name_is_refused(self, blank: str) -> None:
        svc, session, titled = self._bridged()

        with pytest.raises(ValueError, match="A room needs a name"):
            await svc.update_room("agent-1", "room-1", name=blank)

        assert titled == []
        assert not session.committed

    async def test_a_new_name_becomes_the_channels_title(self) -> None:
        svc, session, titled = self._bridged()

        await svc.update_room("agent-1", "room-1", name="n" * 80)
        await svc.update_room("agent-1", "room-1", description="Not the title")

        assert titled == [("chan-1", "n" * 80)]
        assert svc.room_store.linked == ["n" * 64]
        assert session.committed

    @pytest.mark.parametrize(
        ("setup", "reason"),
        [
            ({"refusal": RuntimeError("403")}, "did not take the new name: 403"),
            ({"running": False}, "is not connected"),
        ],
    )
    async def test_a_title_the_channel_cannot_take_changes_nothing(
        self, setup: dict[str, Any], reason: str
    ) -> None:
        svc, session, _ = self._bridged(**setup)

        with pytest.raises(ValueError, match=f"Nothing was changed: .*{reason}"):
            await svc.update_room("agent-1", "room-1", name="Release train")

        assert svc.room_store.linked == []
        assert not session.committed

    @pytest.mark.parametrize(
        "setup",
        [
            {"platform": SlackAdapter, "running": False},
            {"channel_type": "direct"},
            {"channel_type": "group"},
        ],
    )
    async def test_elsewhere_only_the_room_is_renamed(
        self, setup: dict[str, Any]
    ) -> None:
        svc, session, titled = self._bridged(**setup)

        await svc.update_room("agent-1", "room-1", name="Release train")

        assert titled == []
        assert svc.room_store.linked == []
        assert session.committed

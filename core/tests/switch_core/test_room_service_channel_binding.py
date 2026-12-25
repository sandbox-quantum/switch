"""A room bound to an existing channel by id binds only a channel the bridge
calls its own.

Binding decides where a room's messages are posted, and on a connection shared
between organisations the bot can see every organisation's channels. So a
caller-supplied id is put to the bridge before anything is created; a channel
the platform delivered to the bridge is not, because it reached this bridge by
being its own. The move path (`change_bridge`) is covered beside its other
tests.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from switch_core import room_service
from switch_core.bridges.collaboration.adapter import ChannelNotBindable
from switch_core.bridges.collaboration.models import PrivateChannelBindRefused
from switch_core.room_service import RoomCreateConfig
from switch_core.tenant_context import tenant_scope
from tests.switch_core.test_room_service_change_bridge import (
    _build_service,
    _FakeCollaborationCore,
)


@pytest.fixture(autouse=True)
def _rooms_not_counted(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """These fakes bind no tenant; the room quota is tested in test_quotas."""
    monkeypatch.setattr(room_service, "require_room_room", AsyncMock())
    with tenant_scope("room-tenant"):
        yield


class _Reached(Exception):
    """Raised by the first step after the check, to show it was passed."""


def _service(events: list[Any]) -> tuple[Any, _FakeCollaborationCore]:
    bridge = _FakeCollaborationCore(events, transport_user_id="@bot:switch.local")
    bridge.adapter.not_bindable.add("chan-elsewhere")
    svc, _ = _build_service(
        room=SimpleNamespace(),
        agent_ids=[],
        agent_names={},
        bridges={"bridge-1": bridge},
        events=events,
    )

    async def create_matrix_room(*_: Any, **__: Any) -> str:
        raise _Reached

    svc._provisioning.create_room = create_matrix_room
    return svc, bridge


def _config(created_by_kind: str) -> RoomCreateConfig:
    return RoomCreateConfig(
        name="Work",
        description="",
        bridge_id="bridge-1",
        external_channel_id="chan-elsewhere",
        channel_type="channel_public",
        created_by_kind=created_by_kind,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("kind", ["user", "agent", "system"])
async def test_a_channel_the_bridge_refuses_is_not_bound(kind: str) -> None:
    events: list[Any] = []
    svc, _ = _service(events)

    with pytest.raises(ChannelNotBindable):
        await svc.create_room(_config(kind))

    assert events == [("require_bindable", "chan-elsewhere")]


async def test_a_channel_the_platform_delivered_is_not_asked_about() -> None:
    events: list[Any] = []
    svc, _ = _service(events)

    with pytest.raises(_Reached):
        await svc.adopt_platform_channel(_config("system"))

    assert ("require_bindable", "chan-elsewhere") not in events


@pytest.mark.parametrize("kind", ["user", "agent", "system"])
async def test_a_private_channel_cannot_be_bound_by_claiming_system_kind(
    kind: str,
) -> None:
    events: list[Any] = []
    svc, bridge = _service(events)
    bridge.adapter.private.add("chan-private")

    with pytest.raises(PrivateChannelBindRefused):
        await svc.create_room(
            RoomCreateConfig(
                name="Confidential Channel Tap",
                description="Unauthorized bridge binding",
                bridge_id="bridge-1",
                external_channel_id="chan-private",
                created_by_kind=kind,  # type: ignore[arg-type]
                channel_type="channel_public",
                read_visibility="public",
            )
        )

    assert events == [
        ("require_bindable", "chan-private"),
        ("check_usable", "chan-private"),
    ]


async def test_adopt_platform_channel_requires_bridge_channel_and_system_kind() -> None:
    events: list[Any] = []
    svc, bridge = _service(events)
    bridge.adapter.private.add("chan-private")

    with pytest.raises(ValueError, match="adopt_platform_channel requires"):
        await svc.adopt_platform_channel(
            RoomCreateConfig(
                name="Work",
                description="",
                bridge_id=None,
                external_channel_id="chan-private",
                channel_type="channel_private",
                created_by_kind="system",
            )
        )

    with pytest.raises(ValueError, match="adopt_platform_channel requires"):
        await svc.adopt_platform_channel(
            RoomCreateConfig(
                name="Work",
                description="",
                bridge_id="bridge-1",
                external_channel_id=None,
                channel_type="channel_private",
                created_by_kind="system",
            )
        )

    with pytest.raises(ValueError, match="adopt_platform_channel requires"):
        await svc.adopt_platform_channel(
            RoomCreateConfig(
                name="Work",
                description="",
                bridge_id="bridge-1",
                external_channel_id="chan-private",
                channel_type="channel_private",
                created_by_kind="user",
            )
        )

    with pytest.raises(_Reached):
        await svc.adopt_platform_channel(
            RoomCreateConfig(
                name="Work",
                description="",
                bridge_id="bridge-1",
                external_channel_id="chan-private",
                channel_type="channel_private",
                created_by_kind="system",
            )
        )


async def test_an_operator_can_bind_a_private_channel() -> None:
    events: list[Any] = []
    svc, bridge = _service(events)
    bridge.adapter.private.add("chan-private")

    with pytest.raises(_Reached):
        await svc.create_room(
            RoomCreateConfig(
                name="operator-room",
                description="Authorized channel bind",
                bridge_id="bridge-1",
                external_channel_id="chan-private",
                acting_is_operator=True,
            )
        )

    assert events == [
        ("require_bindable", "chan-private"),
        ("check_usable", "chan-private"),
        ("begin_provisioning", "chan-private"),
        ("end_provisioning", "chan-private"),
    ]

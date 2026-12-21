"""Deleting a bridge an install built must be refused, not half-done.

`messaging_installs.bridge_id` is a real foreign key with no `ON DELETE`, and
the delete endpoint tears down every room on the bridge *before* it removes the
bridge itself. Without a guard the ordering plays out as: rooms irreversibly
deleted, Postgres then refuses the bridge deletion, operator gets a 500 — and
the app is still installed with a token nobody revoked.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    Client,
    CollaborationBridge,
    MessagingInstall,
    Room,
    User,
)
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.messaging_install_store import (
    INSTALL_ACTIVE,
    INSTALL_DISCONNECTED,
    MessagingInstallStore,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.gateway.collaborations import (
    _detail,
    _installed_refusal,
    delete_bridge,
)

_BRIDGE_STORE = CollaborationBridgeStore()
_ROOM_STORE = RoomStore()
_INSTALL_STORE = MessagingInstallStore()


class _RecordingRoomService:
    """Remembers the rooms it was told to delete and deletes nothing.

    A spy rather than the real service because the property under test is that
    it is never called at all: an assertion on the list is the assertion that
    the refusal came first.
    """

    def __init__(self) -> None:
        self.deleted: list[str] = []
        self.retired: list[str] = []

    async def delete_room(self, room_id: str, *, retire_channel: bool) -> None:
        self.deleted.append(room_id)
        if retire_channel:
            self.retired.append(room_id)


class _RecordingLifecycle:
    def __init__(self) -> None:
        self.removed: list[str] = []

    async def remove(self, bridge_id: str) -> None:
        self.removed.append(bridge_id)


async def _make_admin(session: AsyncSession) -> User:
    user = User(
        id=f"admin-{uuid.uuid4().hex[:8]}",
        name=f"admin-{uuid.uuid4().hex[:8]}",
        email=f"admin-{uuid.uuid4().hex[:8]}@example.test",
        role="admin",
    )
    session.add(user)
    await session.flush()
    return user


async def _make_bridge(session: AsyncSession) -> str:
    client = Client(
        transport_user_id=f"@bridge-{uuid.uuid4().hex[:12]}:test",
        display_name="bridge client",
        type="bridge",
    )
    session.add(client)
    await session.flush()
    bridge = CollaborationBridge(
        type="slack",
        display_name="Slack",
        client_id=client.id,
        status="active",
    )
    session.add(bridge)
    await session.flush()
    return bridge.id


async def _make_room(session: AsyncSession, *, bridge_id: str) -> str:
    room = Room(
        transport_room_id=f"!{uuid.uuid4().hex[:8]}:test",
        name="bridged room",
        description="mirror of an external channel",
        bridge_id=bridge_id,
        channel_type="channel_public",
        external_channel_id="C123",
    )
    session.add(room)
    await session.flush()
    return room.id


async def _make_install(
    session: AsyncSession, *, bridge_id: str | None, status: str, user_id: str
) -> str:
    install = MessagingInstall(
        platform="slack",
        external_workspace_id=f"T{uuid.uuid4().hex[:8]}",
        encrypted_bot_token="encrypted-placeholder",
        scopes="app_mentions:read,chat:write",
        status=status,
        installed_by_user_id=user_id,
        bridge_id=bridge_id,
    )
    session.add(install)
    await session.flush()
    return install.id


async def test_a_bridge_an_install_built_cannot_be_deleted_here(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        admin = await _make_admin(session)
        bridge_id = await _make_bridge(session)
        room_id = await _make_room(session, bridge_id=bridge_id)
        await _make_install(
            session, bridge_id=bridge_id, status=INSTALL_ACTIVE, user_id=admin.id
        )
        await session.commit()

    room_service = _RecordingRoomService()
    lifecycle = _RecordingLifecycle()
    async with session_factory() as session:
        admin = await _make_admin(session)
        with pytest.raises(HTTPException) as excinfo:
            await delete_bridge(
                bridge_id,
                session,
                _BRIDGE_STORE,
                _ROOM_STORE,
                room_service,  # type: ignore[arg-type]
                _INSTALL_STORE,
                lifecycle,  # type: ignore[arg-type]
                admin,
            )

    assert excinfo.value.status_code == 409
    # The whole point of the ordering: nothing was destroyed on the way to the
    # refusal, so retrying after disconnecting is a clean retry.
    assert room_service.deleted == []
    assert lifecycle.removed == []

    async with session_factory() as session:
        assert await _BRIDGE_STORE.get(session, bridge_id) is not None
        assert await _ROOM_STORE.get(session, room_id) is not None


async def test_the_refusal_names_the_workspace_to_disconnect(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An operator who cannot delete here has to be told where to go instead."""
    async with session_factory() as session:
        admin = await _make_admin(session)
        bridge_id = await _make_bridge(session)
        install_id = await _make_install(
            session, bridge_id=bridge_id, status=INSTALL_ACTIVE, user_id=admin.id
        )
        await session.commit()

    async with session_factory() as session:
        install = await _INSTALL_STORE.get(session, install_id=install_id)
        workspace = install.external_workspace_id
        with pytest.raises(HTTPException) as excinfo:
            await delete_bridge(
                bridge_id,
                session,
                _BRIDGE_STORE,
                _ROOM_STORE,
                _RecordingRoomService(),  # type: ignore[arg-type]
                _INSTALL_STORE,
                _RecordingLifecycle(),  # type: ignore[arg-type]
                await _make_admin(session),
            )

    detail = str(excinfo.value.detail)
    assert workspace in detail
    assert "Slack workspace" in detail
    assert "Disconnect" in detail


async def test_a_bridge_registered_by_hand_still_deletes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        room_id = await _make_room(session, bridge_id=bridge_id)
        await session.commit()

    room_service = _RecordingRoomService()
    lifecycle = _RecordingLifecycle()
    async with session_factory() as session:
        result = await delete_bridge(
            bridge_id,
            session,
            _BRIDGE_STORE,
            _ROOM_STORE,
            room_service,  # type: ignore[arg-type]
            _INSTALL_STORE,
            lifecycle,  # type: ignore[arg-type]
            await _make_admin(session),
        )

    assert result == {"ok": True}
    assert room_service.deleted == [room_id]
    # The bot may already have lost its access, so the channels are left.
    assert room_service.retired == []
    assert lifecycle.removed == [bridge_id]


async def test_a_bridge_whose_install_already_ended_still_deletes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Disconnecting releases the pointer, so an ended install guards nothing.

    The row it leaves behind is a record, not a claim — and a bridge that
    outlived its install is an ordinary bridge again.
    """
    async with session_factory() as session:
        admin = await _make_admin(session)
        bridge_id = await _make_bridge(session)
        await _make_install(
            session, bridge_id=None, status=INSTALL_DISCONNECTED, user_id=admin.id
        )
        await session.commit()

    lifecycle = _RecordingLifecycle()
    async with session_factory() as session:
        await delete_bridge(
            bridge_id,
            session,
            _BRIDGE_STORE,
            _ROOM_STORE,
            _RecordingRoomService(),  # type: ignore[arg-type]
            _INSTALL_STORE,
            lifecycle,  # type: ignore[arg-type]
            await _make_admin(session),
        )

    assert lifecycle.removed == [bridge_id]


async def test_a_bridge_serving_several_installs_is_refused_for_all_of_them(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A tenant's Telegram chats share one bridge, so the guard reads every
    live install behind it, not just the first."""
    async with session_factory() as session:
        admin = await _make_admin(session)
        bridge_id = await _make_bridge(session)
        for _ in range(2):
            await _make_install(
                session, bridge_id=bridge_id, status=INSTALL_ACTIVE, user_id=admin.id
            )
        await session.commit()

    lifecycle = _RecordingLifecycle()
    async with session_factory() as session:
        with pytest.raises(HTTPException) as excinfo:
            await delete_bridge(
                bridge_id,
                session,
                _BRIDGE_STORE,
                _ROOM_STORE,
                _RecordingRoomService(),  # type: ignore[arg-type]
                _INSTALL_STORE,
                lifecycle,  # type: ignore[arg-type]
                await _make_admin(session),
            )

    assert excinfo.value.status_code == 409
    assert "2 Slack workspaces" in str(excinfo.value.detail)
    assert lifecycle.removed == []


@pytest.mark.parametrize(
    ("platform", "said", "unsaid"),
    [
        ("slack", "revokes Switch's token at Slack", "then delete"),
        ("discord", "remove it in Discord", "token"),
        ("teams", "out of every team", "token"),
        ("telegram", "then delete the messaging app here", "token"),
        (
            "signal",
            "menu under Messaging apps on the dashboard, or Disconnect app… on "
            "Console's Messaging apps card",
            "Installed apps",
        ),
    ],
)
def test_the_refusal_says_what_disconnecting_does_on_each_platform(
    platform: str, said: str, unsaid: str
) -> None:
    """Only Slack has a token to revoke, and only a Telegram chat leaves its
    connection behind to be deleted here afterwards."""
    install = MessagingInstall(platform=platform, external_workspace_id="W1")

    refusal = _installed_refusal([install])

    assert "W1" in refusal
    assert said in refusal
    assert unsaid not in refusal


async def _make_signal_bridge(session: AsyncSession, config: dict[str, object]) -> str:
    client = Client(
        transport_user_id=f"@bridge-{uuid.uuid4().hex[:12]}:test",
        display_name="bridge client",
        type="bridge",
    )
    session.add(client)
    await session.flush()
    bridge = CollaborationBridge(
        type="signal",
        display_name="Signal",
        client_id=client.id,
        status="active",
        connection_config=config,
    )
    session.add(bridge)
    await session.flush()
    return bridge.id


_OWN_DAEMON = {"daemon_url": "http://127.0.0.1:8080", "account": "+15550100001"}


@pytest.mark.parametrize(
    "config",
    [
        {**_OWN_DAEMON, "allowed_senders": ["+15550100002"]},
        _OWN_DAEMON,
    ],
    ids=["legacy-keys", "no-event-delivery"],
)
async def test_a_signal_connection_from_an_earlier_release_keeps_its_rooms(
    session_factory: async_sessionmaker[AsyncSession], config: dict[str, object]
) -> None:
    """It can't be changed into one this release runs, only deleted, and the
    upgrade guide promises its rooms stay: detached, as an install's are when
    it is disconnected (`remove`), never deleted."""
    async with session_factory() as session:
        bridge_id = await _make_signal_bridge(session, config)
        room_id = await _make_room(session, bridge_id=bridge_id)
        await session.commit()

    room_service = _RecordingRoomService()
    lifecycle = _RecordingLifecycle()
    async with session_factory() as session:
        result = await delete_bridge(
            bridge_id,
            session,
            _BRIDGE_STORE,
            _ROOM_STORE,
            room_service,  # type: ignore[arg-type]
            _INSTALL_STORE,
            lifecycle,  # type: ignore[arg-type]
            await _make_admin(session),
        )

    assert result == {"ok": True}
    assert room_service.deleted == []
    assert lifecycle.removed == [bridge_id]
    async with session_factory() as session:
        assert await _ROOM_STORE.get(session, room_id) is not None


async def test_a_signal_connection_of_this_release_deletes_its_rooms(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        bridge_id = await _make_signal_bridge(
            session, {**_OWN_DAEMON, "event_delivery": "own_connection"}
        )
        room_id = await _make_room(session, bridge_id=bridge_id)
        await session.commit()

    room_service = _RecordingRoomService()
    async with session_factory() as session:
        await delete_bridge(
            bridge_id,
            session,
            _BRIDGE_STORE,
            _ROOM_STORE,
            room_service,  # type: ignore[arg-type]
            _INSTALL_STORE,
            _RecordingLifecycle(),  # type: ignore[arg-type]
            await _make_admin(session),
        )

    assert room_service.deleted == [room_id]


class _StoppedLifecycle:
    """Answers `_detail` for a bridge that is not running here, as a
    connection from an earlier release is not."""

    def get_adapter(self, bridge_id: str) -> None:
        return None

    def supports_channel_creation(self, bridge_type: str) -> bool:
        return True

    def channel_creation_blocker(
        self, bridge_type: str, config: dict[str, object]
    ) -> None:
        return None

    def supports_private_channels(self, bridge_type: str) -> bool:
        return False

    def adds_creator_to_public_channel(self, bridge_type: str) -> bool:
        return False

    def supports_directory_search(self, bridge_type: str) -> bool:
        return False

    def directory_search_hint(self, bridge_id: str, bridge_type: str) -> str:
        return "Your name"

    def receives_webhooks(self, bridge_type: str) -> bool:
        return False

    def webhook_url(self, bridge_id: str, bridge_type: str) -> None:
        return None

    def typed_commands(
        self, bridge_type: str, config: dict[str, object]
    ) -> dict[str, str]:
        return {}

    def unoffered_platform(self, bridge_type: str) -> None:
        return None

    def shared_claim_attention(self, bridge_id: str) -> None:
        return None

    def agent_bots_owner(self, bridge_type: str, config: dict[str, object]) -> None:
        return None


@pytest.mark.parametrize(
    ("config", "keeps"),
    [
        ({**_OWN_DAEMON, "allowed_senders": ["+15550100002"]}, True),
        (_OWN_DAEMON, True),
        ({**_OWN_DAEMON, "event_delivery": "own_connection"}, False),
    ],
    ids=["legacy-keys", "no-event-delivery", "this-release"],
)
async def test_the_detail_says_which_signal_connections_keep_their_rooms(
    session_factory: async_sessionmaker[AsyncSession],
    config: dict[str, object],
    keeps: bool,
) -> None:
    """What the delete confirmations say about the rooms, read from the same
    rule the delete follows."""
    async with session_factory() as session:
        bridge_id = await _make_signal_bridge(session, config)
        await session.commit()
        bridge = await _BRIDGE_STORE.get(session, bridge_id)
        assert bridge is not None

        detail = await _detail(
            bridge,
            room_count=1,
            collab_lifecycle=_StoppedLifecycle(),  # type: ignore[arg-type]
            administers=True,
        )

    assert detail.keeps_rooms_on_delete is keeps


async def test_the_detail_says_any_other_connection_deletes_its_rooms(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        bridge_id = await _make_bridge(session)
        await session.commit()
        bridge = await _BRIDGE_STORE.get(session, bridge_id)
        assert bridge is not None

        detail = await _detail(
            bridge,
            room_count=1,
            collab_lifecycle=_StoppedLifecycle(),  # type: ignore[arg-type]
            administers=True,
        )

    assert detail.keeps_rooms_on_delete is False

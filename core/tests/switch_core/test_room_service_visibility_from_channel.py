"""A new room takes its visibility from its channel.

A private channel, a group or a DM makes a private room, and a public channel
a public one. A room is private unless the caller asks for public, and it can
never be more visible than its channel. Every room is stored write-private: changing a room is its
owner's (`room_policy`), so the write visibility grants nothing.

Real Postgres; the running bridge is faked.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import update

from switch_core.db.models import Room
from switch_core.db.session_scope import tenant_session
from switch_core.room_policy import visibility_for_channel
from switch_core.room_service import (
    RoomCreateConfig,
    RoomService,
)
from switch_core.tenant_context import tenant_scope
from tests.conftest import RLSHarness
from tests.switch_core.test_room_service_foreign_bridge import (
    _FakeLifecycle,
    _make_bridge,
    _make_tenant,
    _RecordingAdapter,
    _RecordingCollaborationCore,
    _service,
)

pytestmark = pytest.mark.no_ambient_tenant


class _Adapter(_RecordingAdapter):
    """Reports whatever type the test gives an existing channel."""

    checks_channel_membership = False

    def __init__(self, calls: list[str], existing_type: str) -> None:
        super().__init__(calls)
        self._existing_type = existing_type

    async def get_channel_type(self, external_channel_id: str) -> str:
        return self._existing_type

    async def require_bindable_channel(self, external_channel_id: str) -> None:
        return None

    # What the adapter base declares, which main added after this fake.
    private_channel_needs_owner = False
    adds_creator_to_public_channel = True
    platform_name = "Test"
    checks_channel_membership = False

    async def check_channel_usable(self, channel_id: str) -> None:
        return None


class _Lifecycle(_FakeLifecycle):
    def rooms_changed(self, bridge_id: str) -> None:
        return None


@pytest.fixture
async def world(rls_harness: RLSHarness) -> Any:
    tenant = await _make_tenant(rls_harness.owner)
    bridge = await _make_bridge(rls_harness.owner, tenant_id=tenant)
    core = _RecordingCollaborationCore(tenant)
    svc = _service(rls_harness.restricted, {bridge: core})
    svc._collab_lifecycle = _Lifecycle({bridge: core})  # type: ignore[assignment]

    # Who a private channel is for is another test's subject
    # (`test_room_service_channel_checks`); here only its visibility counts.
    async def _no_creator(*_args: Any, **_kwargs: Any) -> None:
        return None

    svc._private_channel_creator = _no_creator  # type: ignore[method-assign]

    async def make(
        existing_type: str = "channel_public",
        *,
        platform_delivered: bool = False,
        **config: Any,
    ) -> Any:
        core.adapter = _Adapter(core.calls, existing_type)
        with tenant_scope(tenant):
            cfg = RoomCreateConfig(name="r", description="d", **config)
            result = (
                await svc.adopt_platform_channel(cfg)
                if platform_delivered
                else await svc.create_room(cfg)
            )
            async with tenant_session(rls_harness.restricted, tenant) as session:
                return await svc._room_store.get(session, result.room.id)

    make.svc = svc  # type: ignore[attr-defined]
    return make, bridge


@pytest.mark.parametrize(
    ("channel_type", "expected"),
    [
        ("channel_public", "public"),
        ("channel_private", "private"),
        ("group", "private"),
        ("direct", "private"),
        ("lobby", "public"),
    ],
)
def test_visibility_for_channel(channel_type: str, expected: str) -> None:
    assert visibility_for_channel(channel_type) == expected


@pytest.mark.parametrize(
    ("config", "channel_type", "read", "write"),
    [
        pytest.param(
            {"channel_type": "channel_private"},
            "channel_private",
            "private",
            "private",
            id="a-new-private-channel-makes-a-private-room",
        ),
        pytest.param(
            {"channel_type": "channel_public"},
            "channel_public",
            "public",
            "private",
            id="a-new-public-channel-makes-a-public-room",
        ),
        pytest.param(
            {},
            "channel_private",
            "private",
            "private",
            id="a-new-channel-is-private-unless-told",
        ),
        pytest.param(
            {"read_visibility": "public"},
            "channel_public",
            "public",
            "private",
            id="asking-for-a-public-room-makes-a-public-channel",
        ),
    ],
)
async def test_a_new_channel_and_its_room_agree(
    world: Any, config: dict[str, str], channel_type: str, read: str, write: str
) -> None:
    make, bridge = world
    room = await make(bridge_id=bridge, **config)
    assert (room.channel_type, room.read_visibility, room.write_visibility) == (
        channel_type,
        read,
        write,
    )


@pytest.mark.parametrize("existing_type", ["channel_private", "lobby"])
async def test_an_existing_channel_is_believed_over_the_caller(
    world: Any, existing_type: str
) -> None:
    """Told it is public, a private channel (or a direct message with the
    app) still makes a private room."""
    make, bridge = world
    room = await make(
        existing_type=existing_type,
        bridge_id=bridge,
        external_channel_id="chan-existing",
        channel_type="channel_public",
        acting_is_operator=True,
    )
    assert room.channel_type == existing_type
    assert room.read_visibility == "private"


async def test_a_channel_the_platform_delivered_follows_it(world: Any) -> None:
    make, bridge = world
    room = await make(
        platform_delivered=True,
        bridge_id=bridge,
        external_channel_id="dm-1",
        channel_type="direct",
        created_by_kind="system",
    )
    assert room.read_visibility == "private"


async def test_a_room_with_no_channel_is_private_unless_told(world: Any) -> None:
    make, _ = world
    room = await make(internal_only=True)
    assert room.channel_type == "channel_private"
    assert (room.read_visibility, room.write_visibility) == ("private", "private")
    room = await make(internal_only=True, read_visibility="public")
    assert (room.channel_type, room.read_visibility) == ("channel_public", "public")


async def test_a_private_room_with_no_channel_needs_no_linked_account(
    world: Any,
) -> None:
    """A Switch Console room or one on no messaging app makes no channel, so
    nobody has to be put in one: going private asks for no linked account."""
    make, _ = world

    async def _refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("no channel, so nobody needs putting in one")

    make.svc._private_channel_creator = _refuse
    room = await make(internal_only=True)
    assert (room.channel_type, room.read_visibility) == ("channel_private", "private")


@pytest.mark.parametrize("channel_type", ["channel_private", "direct"])
async def test_a_room_cannot_be_more_visible_than_its_channel(
    world: Any, channel_type: str
) -> None:
    make, bridge = world
    with pytest.raises(ValueError, match="cannot be public"):
        await make(
            bridge_id=bridge,
            channel_type=channel_type,
            read_visibility="public",
            **({"user_names": ["ada"]} if channel_type == "direct" else {}),
        )


async def test_an_existing_private_channel_cannot_make_a_public_room(
    world: Any,
) -> None:
    make, bridge = world
    with pytest.raises(ValueError, match="cannot be public"):
        await make(
            existing_type="channel_private",
            bridge_id=bridge,
            external_channel_id="chan-existing",
            read_visibility="public",
            acting_is_operator=True,
        )


async def test_an_explicit_private_room_on_a_public_channel_is_kept(
    world: Any,
) -> None:
    make, bridge = world
    room = await make(
        bridge_id=bridge, channel_type="channel_public", read_visibility="private"
    )
    assert room.read_visibility == "private"


async def test_an_unknown_visibility_is_refused(world: Any) -> None:
    make, _ = world
    with pytest.raises(ValueError, match="read_visibility"):
        await make(internal_only=True, read_visibility="everyone")


async def test_changing_a_room_leaves_its_write_visibility_private(
    rls_harness: RLSHarness,
) -> None:
    tenant = await _make_tenant(rls_harness.owner)
    svc: RoomService = _service(rls_harness.restricted, {})
    svc.room_changed = lambda *a: None  # type: ignore[method-assign]
    with tenant_scope(tenant):
        created = await svc.create_room(
            RoomCreateConfig(name="r", description="d", internal_only=True)
        )
        await svc.update_room(created.room.id, read_visibility="private")
        async with tenant_session(rls_harness.restricted, tenant) as session:
            room = await svc._room_store.get(session, created.room.id)
        assert (room.read_visibility, room.write_visibility) == ("private", "private")
        await svc.update_room(created.room.id, read_visibility="public")
        async with tenant_session(rls_harness.restricted, tenant) as session:
            room = await svc._room_store.get(session, created.room.id)
        assert (room.channel_type, room.read_visibility) == ("channel_public", "public")
        with pytest.raises(ValueError, match="read_visibility"):
            await svc.update_room(created.room.id, read_visibility="nobody")


@pytest.mark.parametrize(
    "channel_type", ["channel_private", "group", "direct", "lobby"]
)
async def test_a_private_channel_room_cannot_be_updated_to_public(
    world: Any, channel_type: str
) -> None:
    make, bridge = world
    room = await make(
        existing_type=channel_type,
        bridge_id=bridge,
        external_channel_id=f"chan-{channel_type}",
        # Who may bind a private channel is another test's subject
        # (`test_room_service_channel_checks`).
        acting_is_operator=True,
    )
    with tenant_scope(room.tenant_id):
        with pytest.raises(ValueError, match="cannot be public"):
            await make.svc.update_room(room.id, read_visibility="public")


async def test_a_public_channel_room_can_be_updated_between_private_and_public(
    world: Any,
) -> None:
    make, bridge = world
    room = await make(
        bridge_id=bridge, channel_type="channel_public", read_visibility="private"
    )
    assert room.read_visibility == "private"
    with tenant_scope(room.tenant_id):
        await make.svc.update_room(room.id, read_visibility="public")
        await make.svc.update_room(room.id, read_visibility="private")


async def test_a_bridged_room_with_no_recorded_channel_type_is_not_made_public(
    world: Any, rls_harness: RLSHarness
) -> None:
    make, bridge = world
    room = await make(
        bridge_id=bridge, channel_type="channel_public", read_visibility="private"
    )
    async with tenant_session(rls_harness.restricted, room.tenant_id) as session:
        await session.execute(
            update(Room).where(Room.id == room.id).values(channel_type=None)
        )
        await session.commit()
    with tenant_scope(room.tenant_id):
        with pytest.raises(ValueError, match="never recorded"):
            await make.svc.update_room(room.id, read_visibility="public")

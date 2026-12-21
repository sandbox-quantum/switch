"""Where rooms come only through linked members (`rooms_only_for_linked_members`,
Signal: anyone who has the number can write to the app), a new channel becomes
a room only for a verified linked member of the bridge's workspace. A
stranger's message, command, join or add makes none, and is counted.

Who is a linked member is read from the database (real Postgres): a member of
the bridge's workspace who has confirmed that chat account on this connection.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import (
    InboundAppJoin,
    InboundCommand,
    InboundMessage,
    InboundUserJoin,
)
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    TenantMember,
    User,
)
from switch_core.observability.catalogue import MESSAGING_EVENTS_IGNORED
from switch_core.observability.metrics import MetricsRegistry, install, uninstall

LINKED = "+15550000001"
STRANGER = "+15550000002"


class _PastTheRoom(Exception):
    """Raised by the first step of a message after its room exists: these
    tests stop there."""


def _core(*, rooms_only_for_linked_members: bool) -> CollaborationCore:
    """A core with only what making a room for a new channel touches; the
    linked members are `LINKED` alone, and what it was asked is kept."""
    room = SimpleNamespace(
        id="room-1", tenant_id="tenant-1", transport_room_id="!room-1:test"
    )
    created: list[Any] = []
    asked: list[str] = []

    async def create_room(config: Any) -> SimpleNamespace:
        created.append(config)
        return SimpleNamespace(room=room)

    async def is_linked_member(external_user_id: str) -> bool:
        asked.append(external_user_id)
        return external_user_id == LINKED

    async def nothing(*_args: object, **_kwargs: object) -> None:
        return None

    async def one_agent(channel_id: str, channel_type: str) -> list[str]:
        return ["agent-1"]

    async def no(*_args: object, **_kwargs: object) -> bool:
        return False

    async def past_the_room(*_args: object, **_kwargs: object) -> None:
        raise _PastTheRoom

    core = CollaborationCore.__new__(CollaborationCore)
    core._provisioning_channels = set()
    core._channel_to_room = {}
    core._channel_locks = {}
    core._bridge_id = "bridge-1"
    core._bridge_tenant_id = "tenant-1"
    core._bridge_type = "signal"
    core._bridge_display_name = "Signal"
    core._adapter = SimpleNamespace(  # type: ignore[assignment]
        rooms_only_for_linked_members=rooms_only_for_linked_members,
        invite_may_follow_the_add=lambda: False,
    )
    core._room_service = SimpleNamespace(  # type: ignore[assignment]
        create_room=create_room,
        room_for_channel_elsewhere=AsyncMock(return_value=None),
    )
    core._adopt_existing_room = nothing  # type: ignore[assignment,method-assign]
    core._resolve_agents_for_channel = one_agent  # type: ignore[method-assign]
    core._owner_from_platform_account = nothing  # type: ignore[assignment,method-assign]
    core._is_linked_member = is_linked_member  # type: ignore[method-assign]
    core._is_registered_agent = no  # type: ignore[method-assign]
    core._handle_text_answer = nothing  # type: ignore[assignment,method-assign]
    core._already_handed_in = no  # type: ignore[method-assign]
    core._ensure_human_in_room = nothing  # type: ignore[assignment,method-assign]
    core._repair_placeholder_username = past_the_room  # type: ignore[assignment,method-assign]
    core.add_room_mapping = lambda *args: None  # type: ignore[method-assign]
    core._sync_members_soon = lambda channel_ids: None  # type: ignore[method-assign]
    core._created = created  # type: ignore[attr-defined]
    core._asked = asked  # type: ignore[attr-defined]
    return core


def _ignored(registry: MetricsRegistry) -> list[dict[str, str]]:
    payloads = {p.name: p for p in registry.collect()}
    if MESSAGING_EVENTS_IGNORED.name not in payloads:
        return []
    return [
        {**point.attributes, "count": int(point.value)}  # type: ignore[dict-item]
        for point in payloads[MESSAGING_EVENTS_IGNORED.name].numbers
    ]


@pytest.fixture
def registry():  # type: ignore[no-untyped-def]
    registry = MetricsRegistry()
    install(registry)
    yield registry
    uninstall()


async def _make_room(core: CollaborationCore, acting_sender_id: str | None) -> Any:
    return await core._create_room_for_channel(
        channel_id="G1",
        channel_type="channel_private",
        acting_sender_id=acting_sender_id,
        channel_name="a group",
    )


async def test_a_linked_member_gets_a_room(registry: MetricsRegistry) -> None:
    core = _core(rooms_only_for_linked_members=True)

    assert await _make_room(core, LINKED) == ("room-1", "!room-1:test")
    assert len(core._created) == 1  # type: ignore[attr-defined]
    assert _ignored(registry) == []


@pytest.mark.parametrize("sender", [STRANGER, None])
async def test_a_stranger_or_nobody_gets_no_room_and_is_counted(
    registry: MetricsRegistry, sender: str | None
) -> None:
    core = _core(rooms_only_for_linked_members=True)

    assert await _make_room(core, sender) is None
    assert core._created == []  # type: ignore[attr-defined]
    assert _ignored(registry) == [
        {"platform": "signal", "reason": "not_linked_member", "count": 1}
    ]


async def test_elsewhere_anyone_still_gets_a_room_and_no_one_is_asked(
    registry: MetricsRegistry,
) -> None:
    core = _core(rooms_only_for_linked_members=False)

    assert await _make_room(core, STRANGER) == ("room-1", "!room-1:test")
    assert await _make_room(_core(rooms_only_for_linked_members=False), None) == (
        "room-1",
        "!room-1:test",
    )
    assert core._asked == []  # type: ignore[attr-defined]
    assert _ignored(registry) == []


async def _post(core: CollaborationCore, sender_id: str) -> None:
    message = InboundMessage(
        channel_id="G1",
        channel_type="channel_private",
        sender_id=sender_id,
        sender_name="someone",
        content="hello",
        message_ref="G1:1",
    )
    try:
        await CollaborationCore._handle_inbound_message(core, message)
    except _PastTheRoom:
        pass


async def _command(core: CollaborationCore, sender_id: str) -> None:
    await CollaborationCore._handle_inbound_command(
        core,
        InboundCommand(
            channel_id="G1",
            channel_type="channel_private",
            sender_id=sender_id,
            sender_name="someone",
            command="list-agents",
            args="",
            message_ref="G1:2",
        ),
    )


def _app_join(added_by: str | None) -> InboundAppJoin:
    return InboundAppJoin(
        channel_id="G1",
        channel_type="channel_private",
        channel_name="a group",
        added_by_external_user_id=added_by,
    )


def _user_join(external_user_id: str) -> InboundUserJoin:
    return InboundUserJoin(
        channel_id="G1",
        channel_type="channel_private",
        external_user_id=external_user_id,
        external_username="someone",
        channel_name="a group",
    )


async def test_each_way_into_a_new_channel_asks_about_the_person_acting() -> None:
    """A message or command is its sender's, an add is whoever added the app,
    a join is whoever joined: each is the person asked about, and only a
    linked member's makes the room."""
    for arrive in (
        _post,
        _command,
        lambda core, who: CollaborationCore._handle_app_joined_channel(
            core, _app_join(who)
        ),
        lambda core, who: CollaborationCore._handle_user_joined_channel(
            core, _user_join(who)
        ),
    ):
        stranger = _core(rooms_only_for_linked_members=True)
        await arrive(stranger, STRANGER)
        assert stranger._asked == [STRANGER]  # type: ignore[attr-defined]
        assert stranger._created == []  # type: ignore[attr-defined]

        member = _core(rooms_only_for_linked_members=True)
        await arrive(member, LINKED)
        assert member._asked == [LINKED]  # type: ignore[attr-defined]
        assert len(member._created) == 1  # type: ignore[attr-defined]


async def test_an_add_the_platform_names_no_one_for_makes_no_room() -> None:
    core = _core(rooms_only_for_linked_members=True)

    await CollaborationCore._handle_app_joined_channel(core, _app_join(None))

    assert core._created == []  # type: ignore[attr-defined]
    assert core._asked == []  # type: ignore[attr-defined]


# Who is a linked member, read from the database.


async def _bridge_with_accounts(
    session_factory: async_sessionmaker[AsyncSession],
) -> str:
    """A bridge in the default workspace, and on it: `member-confirmed` (a
    member's confirmed claim), `member-unconfirmed` (a member's claim made
    before confirmation existed), `outsider-confirmed` (a confirmed claim by
    someone not in the workspace) and `unclaimed`."""
    async with session_factory() as session:
        bridge_client = Client(
            transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
            display_name="bridge",
            type="bridge",
        )
        member = User(name="ada", email="ada@example.invalid", role="user")
        outsider = User(name="bo", email="bo@example.invalid", role="user")
        session.add_all([bridge_client, member, outsider])
        await session.flush()
        session.add(
            TenantMember(tenant_id=TENANT_ZERO_ID, user_id=member.id, role="member")
        )
        bridge = CollaborationBridge(
            type="signal",
            display_name="Signal",
            client_id=bridge_client.id,
            status="active",
        )
        session.add(bridge)
        await session.flush()
        for external_id, user, confirmed in (
            ("member-confirmed", member, True),
            ("member-unconfirmed", member, False),
            ("outsider-confirmed", outsider, True),
            ("unclaimed", None, False),
        ):
            platform = Client(
                transport_user_id=f"@{external_id}-{uuid.uuid4().hex[:8]}:test",
                display_name=external_id,
                type="user",
            )
            session.add(platform)
            await session.flush()
            account = ExternalUser(
                bridge_id=bridge.id,
                external_user_id=external_id,
                external_username=external_id,
                client_id=platform.id,
            )
            session.add(account)
            await session.flush()
            if user is not None:
                session.add(
                    ExternalUserClaim(
                        external_user_id=account.id,
                        user_id=user.id,
                        verified_at=datetime.now(UTC) if confirmed else None,
                    )
                )
        await session.commit()
        return bridge.id


@pytest.mark.parametrize(
    ("external_id", "linked"),
    [
        ("member-confirmed", True),
        ("member-unconfirmed", False),
        ("outsider-confirmed", False),
        ("unclaimed", False),
        ("never-seen", False),
    ],
)
async def test_a_linked_member_is_a_member_who_confirmed_the_account(
    session_factory: async_sessionmaker[AsyncSession], external_id: str, linked: bool
) -> None:
    core = CollaborationCore.__new__(CollaborationCore)
    core._session_factory = session_factory
    core._bridge_id = await _bridge_with_accounts(session_factory)
    core._bridge_tenant_id = TENANT_ZERO_ID

    assert await core._is_linked_member(external_id) is linked

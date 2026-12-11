"""What room creation asks before it gives a room a channel. Real Postgres.

A private channel is made only for a room owner with a confirmed linked
account on its platform, or refused before the platform is asked: on a
platform that needs an owner (Teams) that account is named its owner, and
elsewhere it is put in the channel, so the channel is never left with nobody
able to get in. A channel named by id is refused, with a reason the person can act on,
when another room already uses it or the platform says the room cannot use it,
including when two rooms race to the same channel.

A public channel is made whether or not the owner has a confirmed link, and
the owner is put in it when they have one, except on a platform where joining
a public channel means joining more (Teams).

A room an agent makes for people it names is theirs: the agent's owner stays
the room's owner but is put in its channel only when none of the named people
can be, and needs no linked account up front, except where the platform needs
a private channel's owner named as it is made (Teams).
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.models import (
    BridgeOperationError,
    ChannelInUse,
    ChannelNotUsable,
    CreatedChannel,
    PrivateChannelBindRefused,
    PrivateChannelOwnerMissing,
)
from switch_core.config import SwitchConfig
from switch_core.db.models import (
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    Room,
    User,
)
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.room_schedules import ScheduleLimits
from switch_core.room_service import (
    PUBLIC_NO_LINKED_ACCOUNT,
    RoomCreateConfig,
    RoomService,
)

DIRECTORY_ID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
CHANNEL_ACCOUNT = "29:1a2b3c-channel-account"


class _Reached(Exception):
    """Raised by the first step after the channel exists, to stop there."""


class _Adapter:
    platform_name = "Teams"

    def __init__(
        self, *, needs_owner: bool, adds_creator_to_public: bool = True
    ) -> None:
        self.private_channel_needs_owner = needs_owner
        self.adds_creator_to_public_channel = adds_creator_to_public
        self.created: list[dict[str, Any]] = []
        self.checked: list[str] = []
        self.not_usable: dict[str, str] = {}

    def can_own_channel(self, external_user_id: str) -> bool:
        return not external_user_id.startswith("29:")

    async def require_bindable_channel(self, channel_id: str) -> None:
        return None

    async def check_channel_usable(self, channel_id: str) -> None:
        self.checked.append(channel_id)
        if channel_id in self.not_usable:
            raise ChannelNotUsable(self.not_usable[channel_id])

    async def get_channel_type(self, channel_id: str) -> str:
        return "channel_public"

    async def create_channel(
        self,
        name: str,
        topic: str,
        *,
        channel_type: str = "channel_public",
        owner_external_id: str | None = None,
    ) -> CreatedChannel:
        self.created.append(
            {"channel_type": channel_type, "owner_external_id": owner_external_id}
        )
        return CreatedChannel(id="19:new@thread.tacv2", name=name)


class _Core:
    def __init__(self, adapter: _Adapter) -> None:
        self.adapter = adapter

    def begin_provisioning(self, external_channel_id: str) -> None:
        return None

    def end_provisioning(self, external_channel_id: str) -> None:
        return None

    async def announce_connection(self, channel_id: str) -> None:
        return None


class _Lifecycle:
    def __init__(self, bridge_id: str, core: _Core) -> None:
        self._bridges = {bridge_id: core}

    def get(self, bridge_id: str) -> Any:
        return self._bridges.get(bridge_id)

    def typed_commands(self, bridge_type, connection_config):
        return {}

    def channel_creation_blocker(
        self, bridge_type: str, connection_config: object
    ) -> str | None:
        return None


class _StopAtTransportRoom:
    async def create_room(self, name: str, description: str) -> str:
        raise _Reached


class _Never:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"reached: {name}")


def _service(
    session_factory: async_sessionmaker[AsyncSession],
    bridge_id: str,
    adapter: _Adapter,
    provisioning: Any = None,
) -> RoomService:
    never: Any = _Never()
    return RoomService(
        provisioning=provisioning or _StopAtTransportRoom(),
        room_store=RoomStore(),
        agent_store=never,
        client_lifecycle=never,
        collab_lifecycle=_Lifecycle(bridge_id, _Core(adapter)),  # type: ignore[arg-type]
        collab_bridge_store=CollaborationBridgeStore(),
        resource_service=never,
        session_factory=session_factory,
        room_cache=never,
    )


async def _setup(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    linked: list[tuple[str, bool]],
) -> tuple[str, str]:
    """A user, a Teams bridge, and the accounts the user linked on it, each
    `(platform id, confirmed)`. Returns `(user id, bridge id)`."""
    async with session_factory() as session:
        user = User(name="ada", email="ada@example.invalid", role="user")
        session.add(user)
        bridge_client = Client(
            transport_user_id="@bridge:test", display_name="bridge", type="bridge"
        )
        session.add(bridge_client)
        await session.flush()
        bridge = CollaborationBridge(
            type="teams",
            display_name="Teams",
            client_id=bridge_client.id,
            status="active",
        )
        session.add(bridge)
        await session.flush()
        for index, (external_id, confirmed) in enumerate(linked):
            platform = Client(
                transport_user_id=f"@ada-teams-{index}:test",
                display_name="ada",
                type="user",
            )
            session.add(platform)
            await session.flush()
            account = ExternalUser(
                bridge_id=bridge.id,
                external_user_id=external_id,
                external_username="ada",
                client_id=platform.id,
            )
            session.add(account)
            await session.flush()
            session.add(
                ExternalUserClaim(
                    external_user_id=account.id,
                    user_id=user.id,
                    verified_at=datetime.now(UTC) if confirmed else None,
                )
            )
        await session.commit()
        return user.id, bridge.id


def _private(bridge_id: str, owner_id: str | None) -> RoomCreateConfig:
    return RoomCreateConfig(
        name="Secret",
        description="",
        bridge_id=bridge_id,
        channel_type="channel_private",
        owner_id=owner_id,
        created_by_kind="agent",
    )


# ── Private channels that need an owner ──────────────────────────────────────


async def test_a_private_channel_is_owned_by_the_room_owners_linked_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(
        session_factory, linked=[(CHANNEL_ACCOUNT, True), (DIRECTORY_ID, True)]
    )
    adapter = _Adapter(needs_owner=True)

    with pytest.raises(_Reached):
        await _service(session_factory, bridge_id, adapter).create_room(
            _private(bridge_id, user_id)
        )

    assert adapter.created == [
        {"channel_type": "channel_private", "owner_external_id": DIRECTORY_ID}
    ]


async def test_a_private_channel_without_a_linked_account_is_refused_first(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[])
    adapter = _Adapter(needs_owner=True)

    with pytest.raises(PrivateChannelOwnerMissing, match="Link your Teams account"):
        await _service(session_factory, bridge_id, adapter).create_room(
            _private(bridge_id, user_id)
        )

    assert adapter.created == []


async def test_an_unconfirmed_link_does_not_make_anyone_an_owner(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, False)])
    adapter = _Adapter(needs_owner=True)

    with pytest.raises(PrivateChannelOwnerMissing):
        await _service(session_factory, bridge_id, adapter).create_room(
            _private(bridge_id, user_id)
        )

    assert adapter.created == []


async def test_a_link_the_platform_cannot_make_an_owner_is_said_so(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _Adapter(needs_owner=True)

    with pytest.raises(PrivateChannelOwnerMissing, match="cannot be made one"):
        await _service(session_factory, bridge_id, adapter).create_room(
            _private(bridge_id, user_id)
        )

    assert adapter.created == []


async def test_a_room_with_no_owner_cannot_have_a_private_channel_there(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _Adapter(needs_owner=True)

    with pytest.raises(PrivateChannelOwnerMissing):
        await _service(session_factory, bridge_id, adapter).create_room(
            _private(bridge_id, None)
        )


def _public(bridge_id: str, owner_id: str | None) -> RoomCreateConfig:
    return _private(bridge_id, owner_id).model_copy(
        update={"channel_type": "channel_public"}
    )


async def test_a_public_channel_needs_no_linked_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[])
    for needs_owner in (False, True):
        adapter = _Adapter(needs_owner=needs_owner)
        config = _private(bridge_id, user_id).model_copy(
            update={"channel_type": "channel_public"}
        )
        with pytest.raises(_Reached):
            await _service(session_factory, bridge_id, adapter).create_room(config)
        assert adapter.created == [
            {"channel_type": "channel_public", "owner_external_id": None}
        ]


# ── Public channels: the room owner is put in them when they can be ─────────


async def test_a_public_channel_is_made_for_the_owners_confirmed_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _Adapter(needs_owner=False)
    svc = _service(session_factory, bridge_id, adapter)

    _, creator = await svc._create_channel(
        _Core(adapter),  # type: ignore[arg-type]
        bridge_id,
        "Open",
        "",
        "channel_public",
        owner_user_id=user_id,
    )

    assert adapter.created == [
        {"channel_type": "channel_public", "owner_external_id": None}
    ]
    assert creator is not None
    assert creator.external_user_id == CHANNEL_ACCOUNT


@pytest.mark.parametrize(
    ("linked", "owner"),
    [([], True), ([(DIRECTORY_ID, False)], True), ([(DIRECTORY_ID, True)], False)],
    ids=["no-link", "unconfirmed", "no-owner"],
)
async def test_a_public_channel_is_made_without_someone_to_put_in_it(
    session_factory: async_sessionmaker[AsyncSession],
    linked: list[tuple[str, bool]],
    owner: bool,
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=linked)
    adapter = _Adapter(needs_owner=False)
    svc = _service(session_factory, bridge_id, adapter)

    _, creator = await svc._create_channel(
        _Core(adapter),  # type: ignore[arg-type]
        bridge_id,
        "Open",
        "",
        "channel_public",
        owner_user_id=user_id if owner else None,
    )

    assert adapter.created == [
        {"channel_type": "channel_public", "owner_external_id": None}
    ]
    assert creator is None


async def test_nobody_is_put_in_a_public_channel_where_that_joins_more(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Teams: a standard channel's members are the team's.
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _Adapter(needs_owner=True, adds_creator_to_public=False)
    svc = _service(session_factory, bridge_id, adapter)

    _, creator = await svc._create_channel(
        _Core(adapter),  # type: ignore[arg-type]
        bridge_id,
        "Open",
        "",
        "channel_public",
        owner_user_id=user_id,
    )

    assert creator is None


# ── Private channels elsewhere: the room owner is put in them ────────────────


async def test_a_private_channel_elsewhere_is_made_for_the_owners_account(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # No owner is named where the platform needs none, but the account is
    # handed back for the room to put in the channel once it exists.
    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _Adapter(needs_owner=False)
    svc = _service(session_factory, bridge_id, adapter)

    created, creator = await svc._create_channel(
        _Core(adapter),  # type: ignore[arg-type]
        bridge_id,
        "Secret",
        "",
        "channel_private",
        owner_user_id=user_id,
    )

    assert created.id == "19:new@thread.tacv2"
    assert adapter.created == [
        {"channel_type": "channel_private", "owner_external_id": None}
    ]
    assert creator is not None
    assert creator.external_user_id == CHANNEL_ACCOUNT


@pytest.mark.parametrize(
    "linked", [[], [(DIRECTORY_ID, False)]], ids=["none", "unconfirmed"]
)
async def test_a_private_channel_elsewhere_needs_a_confirmed_link(
    session_factory: async_sessionmaker[AsyncSession],
    linked: list[tuple[str, bool]],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=linked)
    adapter = _Adapter(needs_owner=False)

    with pytest.raises(
        PrivateChannelOwnerMissing,
        match="Only the people added to a private Teams channel can see it",
    ):
        await _service(session_factory, bridge_id, adapter).create_room(
            _private(bridge_id, user_id)
        )

    assert adapter.created == []


async def test_a_room_with_no_owner_gets_no_private_channel_elsewhere(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _Adapter(needs_owner=False)

    with pytest.raises(PrivateChannelOwnerMissing):
        await _service(session_factory, bridge_id, adapter).create_room(
            _private(bridge_id, None)
        )

    assert adapter.created == []


# ── Existing channels ────────────────────────────────────────────────────────


def _existing(bridge_id: str, channel_id: str) -> RoomCreateConfig:
    return RoomCreateConfig(
        name="Reuse",
        description="",
        bridge_id=bridge_id,
        external_channel_id=channel_id,
        # Given, as a caller may: the channel is checked anyway.
        channel_type="channel_public",
        created_by_kind="user",
    )


async def _bind_room(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str, channel: str
) -> None:
    async with session_factory() as session:
        session.add(
            Room(
                transport_room_id="!taken:test",
                name="taken",
                description="",
                bridge_id=bridge_id,
                external_channel_id=channel,
            )
        )
        await session.commit()


async def test_a_channel_another_room_uses_is_refused_before_anything_is_made(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, bridge_id = await _setup(session_factory, linked=[])
    await _bind_room(session_factory, bridge_id, "C-TAKEN")
    adapter = _Adapter(needs_owner=False)

    with pytest.raises(ChannelInUse, match="already used by a room"):
        await _service(session_factory, bridge_id, adapter).create_room(
            _existing(bridge_id, "C-TAKEN")
        )

    assert adapter.checked == []


async def test_the_platforms_reason_is_given_for_a_channel_it_cannot_use(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, bridge_id = await _setup(session_factory, linked=[])
    adapter = _Adapter(needs_owner=False)
    adapter.not_usable["C-MISSING"] = "Slack cannot find channel C-MISSING."

    with pytest.raises(ChannelNotUsable, match="Slack cannot find channel"):
        await _service(session_factory, bridge_id, adapter).create_room(
            _existing(bridge_id, "C-MISSING")
        )

    assert adapter.checked == ["C-MISSING"]


async def test_two_rooms_racing_to_one_channel_leave_the_loser_a_conflict(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, bridge_id = await _setup(session_factory, linked=[])
    adapter = _Adapter(needs_owner=False)

    class _Provisioning:
        async def create_room(self, name: str, description: str) -> str:
            # The other room binds the channel after this one checked it.
            await _bind_room(session_factory, bridge_id, "C-RACED")
            return "!loser:test"

    svc = _service(session_factory, bridge_id, adapter, _Provisioning())

    with pytest.raises(ChannelInUse):
        await svc.create_room(_existing(bridge_id, "C-RACED"))

    async with session_factory() as session:
        count = await session.scalar(
            select(func.count()).where(Room.external_channel_id == "C-RACED")
        )
    assert count == 1


async def test_losing_a_race_while_binding_an_existing_room_is_a_conflict(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same race on the path that binds a room that already exists, against
    the real unique index: the refusal comes back as `ChannelInUse`, whether
    the database raises it on the write or at commit."""
    _, bridge_id = await _setup(session_factory, linked=[])
    async with session_factory() as session:
        loser = Room(transport_room_id="!loser:test", name="loser", description="")
        session.add(loser)
        await session.commit()
        loser_id = loser.id
    adapter = _Adapter(needs_owner=False)
    svc = _service(session_factory, bridge_id, adapter)

    async def other_room_binds_it_meanwhile(*_: Any, **__: Any) -> None:
        # Passes the check, then loses the channel before writing.
        await _bind_room(session_factory, bridge_id, "C-RACED")

    monkeypatch.setattr(svc, "_require_channel_unused", other_room_binds_it_meanwhile)

    with pytest.raises(ChannelInUse):
        await svc.link_bridge_to_room(
            loser_id,
            bridge_id,
            "channel_public",
            external_channel_id="C-RACED",
            acting_user_id=None,
            acting_is_operator=True,
        )

    async with session_factory() as session:
        reloaded = await session.get(Room, loser_id)
    assert reloaded is not None and reloaded.external_channel_id is None


# ── Existing private channels: who may bind one ─────────────────────────────


class _PrivateAdapter(_Adapter):
    """An adapter whose channel `C-PRIVATE` is private, and which can say who
    is in it (unless `checks_channel_membership` is turned off)."""

    def __init__(
        self, *, members: Collection[str] = (), checks_membership: bool = True
    ) -> None:
        super().__init__(needs_owner=False)
        self.checks_channel_membership = checks_membership
        self.members = set(members)
        self.asked: list[tuple[str, str]] = []
        self.lookup_error: Exception | None = None

    async def get_channel_type(self, channel_id: str) -> str:
        return "channel_private" if channel_id == "C-PRIVATE" else "channel_public"

    async def is_channel_member(self, channel_id: str, external_user_id: str) -> bool:
        self.asked.append((channel_id, external_user_id))
        if self.lookup_error is not None:
            raise self.lookup_error
        return external_user_id in self.members


def _bind(
    bridge_id: str,
    channel_id: str,
    *,
    user_id: str | None,
    is_admin: bool,
    is_operator: bool,
) -> RoomCreateConfig:
    return RoomCreateConfig(
        name="Reuse",
        description="",
        bridge_id=bridge_id,
        external_channel_id=channel_id,
        created_by_kind="user",
        owner_id=user_id,
        acting_user_id=user_id,
        acting_is_admin=is_admin,
        acting_is_operator=is_operator,
    )


async def test_a_workspace_admin_shows_they_are_in_a_private_channel_like_anyone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[])
    adapter = _PrivateAdapter()

    with pytest.raises(PrivateChannelBindRefused, match="Only a member of the channel"):
        await _service(session_factory, bridge_id, adapter).create_room(
            _bind(
                bridge_id,
                "C-PRIVATE",
                user_id=user_id,
                is_admin=True,
                is_operator=False,
            )
        )


async def test_the_operator_binds_a_private_channel_without_being_in_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[])
    adapter = _PrivateAdapter()

    with pytest.raises(_Reached):
        await _service(session_factory, bridge_id, adapter).create_room(
            _bind(
                bridge_id, "C-PRIVATE", user_id=user_id, is_admin=True, is_operator=True
            )
        )

    assert adapter.asked == []


async def test_a_member_of_a_private_channel_binds_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _PrivateAdapter(members=[DIRECTORY_ID])

    with pytest.raises(_Reached):
        await _service(session_factory, bridge_id, adapter).create_room(
            _bind(
                bridge_id,
                "C-PRIVATE",
                user_id=user_id,
                is_admin=False,
                is_operator=False,
            )
        )

    assert adapter.asked == [("C-PRIVATE", DIRECTORY_ID)]


async def test_someone_not_in_a_private_channel_cannot_bind_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _PrivateAdapter(members=["someone-else"])

    with pytest.raises(
        PrivateChannelBindRefused, match="the Teams account linked to you is not in it"
    ):
        await _service(session_factory, bridge_id, adapter).create_room(
            _bind(
                bridge_id,
                "C-PRIVATE",
                user_id=user_id,
                is_admin=False,
                is_operator=False,
            )
        )

    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Room)) == 0


async def test_an_unconfirmed_account_does_not_show_membership(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, False)])
    adapter = _PrivateAdapter(members=[DIRECTORY_ID])

    with pytest.raises(PrivateChannelBindRefused, match="no Teams account linked"):
        await _service(session_factory, bridge_id, adapter).create_room(
            _bind(
                bridge_id,
                "C-PRIVATE",
                user_id=user_id,
                is_admin=False,
                is_operator=False,
            )
        )

    assert adapter.asked == []


async def test_nobody_to_act_for_cannot_bind_a_private_channel(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An agent with no owner acts for nobody, so is no admin and in no
    channel."""
    _, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _PrivateAdapter(members=[DIRECTORY_ID])

    with pytest.raises(PrivateChannelBindRefused):
        await _service(session_factory, bridge_id, adapter).create_room(
            _bind(
                bridge_id, "C-PRIVATE", user_id=None, is_admin=False, is_operator=False
            )
        )


async def test_where_membership_cannot_be_read_only_the_operator_binds_a_private_channel(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _PrivateAdapter(members=[DIRECTORY_ID], checks_membership=False)

    for is_admin in (False, True):
        with pytest.raises(
            PrivateChannelBindRefused,
            match="only the server's operator can connect one",
        ):
            await _service(session_factory, bridge_id, adapter).create_room(
                _bind(
                    bridge_id,
                    "C-PRIVATE",
                    user_id=user_id,
                    is_admin=is_admin,
                    is_operator=False,
                )
            )
    assert adapter.asked == []

    with pytest.raises(_Reached):
        await _service(session_factory, bridge_id, adapter).create_room(
            _bind(
                bridge_id, "C-PRIVATE", user_id=user_id, is_admin=True, is_operator=True
            )
        )


async def test_anyone_still_binds_a_public_channel(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[])
    adapter = _PrivateAdapter(checks_membership=False)

    with pytest.raises(_Reached):
        await _service(session_factory, bridge_id, adapter).create_room(
            _bind(
                bridge_id,
                "C-PUBLIC",
                user_id=user_id,
                is_admin=False,
                is_operator=False,
            )
        )

    assert adapter.asked == []


async def test_a_failed_membership_lookup_refuses_the_bind(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _PrivateAdapter(members=[DIRECTORY_ID])
    adapter.lookup_error = BridgeOperationError("Slack would not say: ratelimited.")

    with pytest.raises(BridgeOperationError, match="ratelimited"):
        await _service(session_factory, bridge_id, adapter).create_room(
            _bind(
                bridge_id,
                "C-PRIVATE",
                user_id=user_id,
                is_admin=False,
                is_operator=False,
            )
        )

    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Room)) == 0


async def test_a_private_channel_cannot_be_bound_as_a_public_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A member of the channel binds it, but not so the whole workspace can
    read it: the type the caller gives is not believed, and a public room is
    refused."""
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _PrivateAdapter(members=[DIRECTORY_ID])
    config = _bind(
        bridge_id, "C-PRIVATE", user_id=user_id, is_admin=False, is_operator=False
    )
    config.channel_type = "channel_public"
    config.read_visibility = "public"

    with pytest.raises(ValueError, match="cannot be public"):
        await _service(session_factory, bridge_id, adapter).create_room(config)


async def test_a_member_binding_a_public_room_to_a_private_channel_makes_it_private(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    async with session_factory() as session:
        room = Room(
            transport_room_id="!open:test",
            name="open",
            description="",
            read_visibility="public",
        )
        session.add(room)
        await session.commit()
        room_id = room.id
    adapter = _PrivateAdapter(members=[DIRECTORY_ID])
    svc = _service(session_factory, bridge_id, adapter)

    def _stop_after_the_write(*_: Any) -> None:
        raise _Reached

    svc._collab_lifecycle.get(bridge_id).add_room_mapping = _stop_after_the_write

    with pytest.raises(_Reached):
        await svc.link_bridge_to_room(
            room_id,
            bridge_id,
            "channel_public",
            external_channel_id="C-PRIVATE",
            acting_user_id=user_id,
            acting_is_operator=False,
        )

    async with session_factory() as session:
        reloaded = await session.get(Room, room_id)
    assert reloaded is not None
    assert (reloaded.channel_type, reloaded.read_visibility) == (
        "channel_private",
        "private",
    )


async def test_binding_an_existing_room_to_a_private_channel_asks_too(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    async with session_factory() as session:
        room = Room(transport_room_id="!existing:test", name="existing", description="")
        session.add(room)
        await session.commit()
        room_id = room.id
    adapter = _PrivateAdapter(members=["someone-else"])

    with pytest.raises(PrivateChannelBindRefused):
        await _service(session_factory, bridge_id, adapter).link_bridge_to_room(
            room_id,
            bridge_id,
            "channel_private",
            external_channel_id="C-PRIVATE",
            acting_user_id=user_id,
            acting_is_operator=False,
        )

    async with session_factory() as session:
        reloaded = await session.get(Room, room_id)
    assert reloaded is not None and reloaded.external_channel_id is None


# ── The whole creation: who ends up in a new private channel ─────────────────


class _FlowAdapter(_Adapter):
    def __init__(self, *, needs_owner: bool, refuses: Collection[str] = ()) -> None:
        super().__init__(needs_owner=needs_owner)
        self.added: list[list[str]] = []
        self._refuses = set(refuses)

    async def ensure_channel_subscriptions(self, channels: Any) -> None:
        return None

    async def add_agents_to_channel(self, channel_id: str, names: list[str]) -> None:
        return None

    async def add_users_to_channel(
        self, channel_id: str, user_names: list[str], user_external_ids: list[str]
    ) -> list[str]:
        self.added.append(list(user_external_ids))
        return [each for each in user_external_ids if each in self._refuses]


class _FlowCore(_Core):
    _workspace_consumer_transport_user_id = "@bridge:test"

    def __init__(self, adapter: _Adapter, known: dict[str, str]) -> None:
        super().__init__(adapter)
        self._known = known
        self.in_room: list[str] = []

    def add_room_mapping(self, *args: Any) -> None:
        return None

    async def resolve_external_user_id_map(
        self, user_names: list[str]
    ) -> dict[str, str]:
        return {n: self._known[n] for n in user_names if n in self._known}

    async def ensure_users_in_room(
        self, room_id: str, transport_room_id: str, user_names: list[str]
    ) -> None:
        self.in_room.extend(self._known[n] for n in user_names if n in self._known)

    async def ensure_external_users_in_room(
        self, room_id: str, transport_room_id: str, external_user_ids: list[str]
    ) -> None:
        self.in_room.extend(external_user_ids)


class _FlowLifecycle(_Lifecycle):
    def rooms_changed(self, bridge_id: str) -> None:
        return None


class _FlowProvisioning:
    async def create_room(self, name: str, description: str) -> str:
        return "!secret:test"

    async def invite_to_room(self, transport_room_id: str, user_id: str) -> None:
        return None


class _NoClients:
    def get_by_type(self, client_type: str, tenant_id: str) -> list[Any]:
        return []


def _flow_service(
    session_factory: async_sessionmaker[AsyncSession],
    bridge_id: str,
    core: _FlowCore,
) -> RoomService:
    svc = _service(session_factory, bridge_id, core.adapter, _FlowProvisioning())  # type: ignore[arg-type]
    svc._collab_lifecycle = _FlowLifecycle(bridge_id, core)  # type: ignore[assignment]
    svc._client_lifecycle = _NoClients()  # type: ignore[assignment]
    return svc


async def test_the_creator_is_put_in_their_new_private_channel_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Named in the request too, as a Console chat names its creator: the
    # platform is asked once, and everyone else is still added.
    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _FlowAdapter(needs_owner=False)
    core = _FlowCore(adapter, known={"ada": CHANNEL_ACCOUNT, "bob": "U-BOB"})
    config = _private(bridge_id, user_id).model_copy(
        update={"user_names": ["ada", "bob"], "created_by_kind": "user"}
    )

    result = await _flow_service(session_factory, bridge_id, core).create_room(config)

    assert adapter.added == [[CHANNEL_ACCOUNT], ["U-BOB"]]
    assert CHANNEL_ACCOUNT in core.in_room
    assert result.failed_attachments == []


async def test_the_owner_named_on_teams_is_not_added_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _FlowAdapter(needs_owner=True)
    core = _FlowCore(adapter, known={})

    await _flow_service(session_factory, bridge_id, core).create_room(
        _private(bridge_id, user_id)
    )

    assert adapter.created[0]["owner_external_id"] == DIRECTORY_ID
    assert adapter.added == []
    assert core.in_room == [DIRECTORY_ID]


async def test_the_creator_is_put_in_their_new_public_channel_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _FlowAdapter(needs_owner=False)
    core = _FlowCore(adapter, known={"ada": CHANNEL_ACCOUNT, "bob": "U-BOB"})
    config = _public(bridge_id, user_id).model_copy(
        update={"user_names": ["ada", "bob"], "created_by_kind": "user"}
    )

    result = await _flow_service(session_factory, bridge_id, core).create_room(config)

    assert adapter.added == [[CHANNEL_ACCOUNT], ["U-BOB"]]
    assert CHANNEL_ACCOUNT in core.in_room
    assert result.failed_attachments == []


async def test_a_public_channel_without_a_link_is_made_with_nobody_added(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[])
    adapter = _FlowAdapter(needs_owner=False)
    core = _FlowCore(adapter, known={})

    result = await _flow_service(session_factory, bridge_id, core).create_room(
        _public(bridge_id, user_id)
    )

    assert adapter.created == [
        {"channel_type": "channel_public", "owner_external_id": None}
    ]
    assert adapter.added == []
    assert core.in_room == []
    assert result.failed_attachments == []


async def test_a_platform_refusing_the_creator_of_a_public_channel_is_reported(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _FlowAdapter(needs_owner=False, refuses=[CHANNEL_ACCOUNT])
    core = _FlowCore(adapter, known={})

    result = await _flow_service(session_factory, bridge_id, core).create_room(
        _public(bridge_id, user_id)
    )

    assert result.failed_attachments == [
        {
            "kind": "user",
            "id": "ada",
            "error": "the platform would not add you to the channel",
        }
    ]


# ── No choice made and no linked account: a public channel, said so ─────────


def _unchosen(bridge_id: str, owner_id: str | None) -> RoomCreateConfig:
    return _private(bridge_id, owner_id).model_copy(update={"channel_type": None})


@pytest.mark.parametrize("needs_owner", [False, True])
@pytest.mark.parametrize(
    "config",
    [_unchosen],
    ids=["omitted"],
)
async def test_no_choice_and_no_linked_account_makes_a_public_room_and_says_why(
    session_factory: async_sessionmaker[AsyncSession],
    needs_owner: bool,
    config: Any,
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[])
    adapter = _FlowAdapter(needs_owner=needs_owner)
    core = _FlowCore(adapter, known={})

    result = await _flow_service(session_factory, bridge_id, core).create_room(
        config(bridge_id, user_id)
    )

    # Public on both counts: never a private channel with a public room.
    assert adapter.created == [
        {"channel_type": "channel_public", "owner_external_id": None}
    ]
    assert result.room.channel_type == "channel_public"
    assert result.room.read_visibility == "public"
    (note,) = result.failed_attachments
    assert note["id"] == PUBLIC_NO_LINKED_ACCOUNT
    assert "Link your account to make it private" in note["error"]


@pytest.mark.parametrize(
    "update",
    [
        {"channel_type": "channel_private"},
        {"channel_type": None, "read_visibility": "private"},
        # A template that requires a private channel (`require_private`).
        {"channel_type": "channel_private", "from_template": True},
        # Any template's room: a run shows no choice, so it never falls back.
        {"channel_type_is_default": True, "from_template": True},
        {"channel_type": None, "from_template": True},
    ],
    ids=[
        "private-channel",
        "private-room",
        "template-requires-private",
        "template-default",
        "template-omitted",
    ],
)
async def test_asking_for_private_without_a_linked_account_is_still_refused(
    session_factory: async_sessionmaker[AsyncSession],
    update: dict[str, Any],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[])
    adapter = _Adapter(needs_owner=False)
    config = _private(bridge_id, user_id).model_copy(update=update)

    with pytest.raises(PrivateChannelOwnerMissing):
        await _service(session_factory, bridge_id, adapter).create_room(config)

    assert adapter.created == []


async def test_no_choice_with_a_linked_account_is_still_private(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _FlowAdapter(needs_owner=False)
    core = _FlowCore(adapter, known={})

    result = await _flow_service(session_factory, bridge_id, core).create_room(
        _unchosen(bridge_id, user_id)
    )

    assert adapter.created[0]["channel_type"] == "channel_private"
    assert result.room.read_visibility == "private"
    assert result.failed_attachments == []


# ── A room an agent makes for people it names ───────────────────────────────
#
# The room service branches on two adapter flags, never on the platform, so
# the behaviour is tested on one platform per combination of flags, and a
# table pins which combination each platform has. Slack's, Discord's and
# Mattermost's channels are made by Switch's own account (bot or admin), which
# is in the channel and can let people in later; a private Teams channel needs
# a person named its owner as it is made; Telegram makes no channels at all.


def _adapter_class(bridge: str) -> Any:
    from switch_core.bridges.collaboration.discord.adapter import DiscordAdapter
    from switch_core.bridges.collaboration.mattermost.adapter import (
        MattermostAdapter,
    )
    from switch_core.bridges.collaboration.slack.adapter import SlackAdapter
    from switch_core.bridges.collaboration.teams.adapter import TeamsAdapter
    from switch_core.bridges.collaboration.telegram.adapter import TelegramAdapter

    return {
        "slack": SlackAdapter,
        "discord": DiscordAdapter,
        "mattermost": MattermostAdapter,
        "teams": TeamsAdapter,
        "telegram": TelegramAdapter,
    }[bridge]


@pytest.mark.parametrize(
    ("bridge", "makes_channels", "needs_owner", "adds_creator_to_public"),
    [
        ("slack", True, False, True),
        ("discord", True, False, True),
        ("mattermost", True, False, True),
        ("teams", True, True, False),
        ("telegram", False, False, True),
    ],
)
def test_what_each_platform_needs_of_a_new_channel(
    bridge: str, makes_channels: bool, needs_owner: bool, adds_creator_to_public: bool
) -> None:
    cls = _adapter_class(bridge)
    assert cls.supports_channel_creation is makes_channels
    assert cls.private_channel_needs_owner is needs_owner
    assert cls.adds_creator_to_public_channel is adds_creator_to_public


class _BridgeAdapter(_FlowAdapter):
    def __init__(self, bridge: str, *, refuses: Collection[str] = ()) -> None:
        cls = _adapter_class(bridge)
        super().__init__(needs_owner=cls.private_channel_needs_owner, refuses=refuses)
        self.adds_creator_to_public_channel = cls.adds_creator_to_public_channel


def _for_people(
    bridge_id: str, owner_id: str, channel_type: str, user_names: list[str]
) -> RoomCreateConfig:
    return _private(bridge_id, owner_id).model_copy(
        update={"channel_type": channel_type, "user_names": user_names}
    )


# Slack, Discord and Mattermost share their flags (see the table above).
SELF_HOSTED = "slack"


@pytest.mark.parametrize("channel_type", ["channel_private", "channel_public"])
async def test_an_agents_room_for_named_people_leaves_its_owner_out(
    session_factory: async_sessionmaker[AsyncSession],
    channel_type: str,
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _BridgeAdapter(SELF_HOSTED)
    core = _FlowCore(adapter, known={"bob": "U-BOB"})

    result = await _flow_service(session_factory, bridge_id, core).create_room(
        _for_people(bridge_id, user_id, channel_type, ["bob"])
    )

    assert adapter.created == [
        {"channel_type": channel_type, "owner_external_id": None}
    ]
    assert adapter.added == [["U-BOB"]]
    assert core.in_room == ["U-BOB"]
    assert result.room.owner_id == user_id
    assert result.failed_attachments == []


async def test_one_named_person_getting_in_is_enough_to_leave_the_owner_out(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _BridgeAdapter(SELF_HOSTED)
    core = _FlowCore(adapter, known={"bob": "U-BOB"})

    result = await _flow_service(session_factory, bridge_id, core).create_room(
        _for_people(bridge_id, user_id, "channel_private", ["bob", "carol"])
    )

    assert adapter.added == [["U-BOB"]]
    assert CHANNEL_ACCOUNT not in core.in_room
    assert [each["id"] for each in result.failed_attachments] == ["carol"]


async def test_an_agents_private_room_for_named_people_needs_no_linked_owner(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[])
    adapter = _BridgeAdapter(SELF_HOSTED)
    core = _FlowCore(adapter, known={"bob": "U-BOB"})

    result = await _flow_service(session_factory, bridge_id, core).create_room(
        _for_people(bridge_id, user_id, "channel_private", ["bob"])
    )

    assert result.room.channel_type == "channel_private"
    assert adapter.added == [["U-BOB"]]
    assert core.in_room == ["U-BOB"]
    assert result.failed_attachments == []


@pytest.mark.parametrize("miss", ["unknown", "refused"])
async def test_the_owner_is_the_fallback_when_nobody_named_gets_in(
    session_factory: async_sessionmaker[AsyncSession],
    miss: str,
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _BridgeAdapter(SELF_HOSTED, refuses=["U-BOB"])
    core = _FlowCore(adapter, known={"bob": "U-BOB"} if miss == "refused" else {})

    result = await _flow_service(session_factory, bridge_id, core).create_room(
        _for_people(bridge_id, user_id, "channel_private", ["bob"])
    )

    tried_bob = [["U-BOB"]] if miss == "refused" else []
    assert adapter.added == [*tried_bob, [CHANNEL_ACCOUNT]]
    assert CHANNEL_ACCOUNT in core.in_room
    assert [each["id"] for each in result.failed_attachments] == ["bob"]


async def test_with_nobody_to_fall_back_on_the_misses_are_reported(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # The platform's own account made the channel and can let people in
    # later, so it is made, and the agent told who did not get in.
    user_id, bridge_id = await _setup(session_factory, linked=[])
    adapter = _BridgeAdapter(SELF_HOSTED)
    core = _FlowCore(adapter, known={})

    result = await _flow_service(session_factory, bridge_id, core).create_room(
        _for_people(bridge_id, user_id, "channel_private", ["bob"])
    )

    assert adapter.created[0]["channel_type"] == "channel_private"
    assert adapter.added == []
    assert result.failed_attachments == [
        {
            "kind": "user",
            "id": "bob",
            "error": "no account with this name is known on the bridge",
        }
    ]


async def test_an_agents_private_room_for_nobody_still_needs_a_linked_owner(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[])
    adapter = _BridgeAdapter(SELF_HOSTED)
    core = _FlowCore(adapter, known={})

    with pytest.raises(PrivateChannelOwnerMissing):
        await _flow_service(session_factory, bridge_id, core).create_room(
            _for_people(bridge_id, user_id, "channel_private", [])
        )
    assert adapter.created == []


async def test_a_persons_room_still_puts_them_in_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _BridgeAdapter(SELF_HOSTED)
    core = _FlowCore(adapter, known={"bob": "U-BOB"})
    config = _for_people(bridge_id, user_id, "channel_private", ["bob"]).model_copy(
        update={"created_by_kind": "user"}
    )

    await _flow_service(session_factory, bridge_id, core).create_room(config)

    assert adapter.added == [[CHANNEL_ACCOUNT], ["U-BOB"]]
    assert CHANNEL_ACCOUNT in core.in_room


async def test_an_agents_room_from_a_template_leaves_its_owner_out_too(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # A template run by an agent makes its rooms as that agent: the people
    # its `users:` names are who goes in.
    from switch_core.agent_runs import AgentOrigin
    from switch_core.bridges.resource.service import ResourceService
    from switch_core.db.stores.agent_store import AgentStore
    from switch_core.db.stores.document_store import DocumentStore
    from switch_core.db.stores.external_user_store import ExternalUserStore
    from switch_core.db.stores.package_store import PackageStore
    from switch_core.db.stores.reference_store import ReferenceStore
    from switch_core.db.stores.reference_type_store import ReferenceTypeStore
    from switch_core.db.stores.room_group_store import RoomGroupStore
    from switch_core.db.stores.room_link_store import RoomLinkStore
    from switch_core.db.stores.room_role_store import RoomRoleStore
    from switch_core.rooms_yaml import RoomYamlService
    from tests.switch_core.test_rooms_yaml import _make_agent

    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    async with session_factory() as session:
        runner = await _make_agent(session, "runner", user_id)
        await session.commit()
    adapter = _BridgeAdapter(SELF_HOSTED)
    core = _FlowCore(adapter, known={"bob": "U-BOB"})
    rooms = _flow_service(session_factory, bridge_id, core)
    yaml = RoomYamlService(
        room_service=rooms,
        resource_service=ResourceService(
            reference_store=ReferenceStore(),
            reference_type_store=ReferenceTypeStore(),
            document_store=DocumentStore(),
            package_store=PackageStore(),
            room_link_store=RoomLinkStore(),
            session_factory=session_factory,
        ),
        room_store=RoomStore(),
        agent_store=AgentStore(),
        bridge_store=CollaborationBridgeStore(),
        external_user_store=ExternalUserStore(),
        room_role_store=RoomRoleStore(),
        session_factory=session_factory,
        room_group_store=RoomGroupStore(),
        telemetry=None,
        console_rooms=None,
        schedule_limits=ScheduleLimits.from_config(SwitchConfig.model_construct()),
    )
    # The fixture's bridge is named "Teams"; this adapter has Slack's flags.
    spec, _ = yaml.parse(
        """
        room:
          name: "For Bob"
          description: "made from a template"
          bridge: "Teams"
          channel_type: channel_private
          users: [bob]
        """
    )

    await yaml.provision(
        spec,
        user_id=user_id,
        is_admin=False,
        is_operator=False,
        origin=AgentOrigin(
            agent_id=runner.id,
            agent_name=runner.name,
            owner_id=user_id,
            owner_name="ada",
            parent_room_id=None,
            run_id=None,
        ),
    )

    assert adapter.added == [["U-BOB"]]
    assert CHANNEL_ACCOUNT not in core.in_room


async def test_teams_still_makes_the_owner_own_an_agents_private_channel(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _BridgeAdapter("teams")
    core = _FlowCore(adapter, known={"bob": "U-BOB"})

    await _flow_service(session_factory, bridge_id, core).create_room(
        _for_people(bridge_id, user_id, "channel_private", ["bob"])
    )

    assert adapter.created[0]["owner_external_id"] == DIRECTORY_ID
    assert adapter.added == [["U-BOB"]]
    assert DIRECTORY_ID in core.in_room and "U-BOB" in core.in_room


async def test_teams_still_needs_a_linked_owner_for_an_agents_private_channel(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    user_id, bridge_id = await _setup(session_factory, linked=[])
    adapter = _BridgeAdapter("teams")
    core = _FlowCore(adapter, known={"bob": "U-BOB"})

    with pytest.raises(PrivateChannelOwnerMissing):
        await _flow_service(session_factory, bridge_id, core).create_room(
            _for_people(bridge_id, user_id, "channel_private", ["bob"])
        )
    assert adapter.created == []


@pytest.mark.parametrize("miss", ["named", "fallback"])
async def test_teams_public_channels_never_add_the_owner(
    session_factory: async_sessionmaker[AsyncSession],
    miss: str,
) -> None:
    # A standard channel's members are the team's: Switch never adds the
    # owner there, so there is no fallback to make either.
    user_id, bridge_id = await _setup(session_factory, linked=[(DIRECTORY_ID, True)])
    adapter = _BridgeAdapter("teams")
    core = _FlowCore(adapter, known={"bob": "U-BOB"} if miss == "named" else {})

    await _flow_service(session_factory, bridge_id, core).create_room(
        _for_people(bridge_id, user_id, "channel_public", ["bob"])
    )

    assert adapter.added == ([["U-BOB"]] if miss == "named" else [])
    assert DIRECTORY_ID not in core.in_room


async def test_telegram_makes_no_channel_so_adds_nobody(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from switch_core.bridges.collaboration.models import ChannelCreationUnsupported

    class _Telegram(_FlowAdapter):
        async def create_channel(self, *args: Any, **kwargs: Any) -> CreatedChannel:
            raise ChannelCreationUnsupported("Telegram bots cannot create chats")

    user_id, bridge_id = await _setup(session_factory, linked=[(CHANNEL_ACCOUNT, True)])
    adapter = _Telegram(needs_owner=False)
    core = _FlowCore(adapter, known={"bob": "U-BOB"})

    with pytest.raises(ChannelCreationUnsupported):
        await _flow_service(session_factory, bridge_id, core).create_room(
            _for_people(bridge_id, user_id, "channel_public", ["bob"])
        )
    assert adapter.added == []
    assert core.in_room == []

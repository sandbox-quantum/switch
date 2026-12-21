"""Moving a room onto another app of the very channel it is bound to, as when
two Slack apps of one Enterprise org serve the same channel and the newer one
is added to it.

Against a real PostgreSQL and the real provisioning, because what matters is
what the tables end up holding: the room on the new bridge, the bridge's
record of which post is which message with it, the channel still counted as
told it is connected, the people's account links carried, and the old app's
records of them out of the room without a departure written. The running
bridges are faked; the one that takes the room tells the channel it is
connected the way the real one does, through the notice store's claim.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.slack.adapter import SlackAdapter
from switch_core.db.models import (
    TENANT_ZERO_ID,
    BridgeMessageMap,
    ChannelConnectionNotice,
    Client,
    ClientRoom,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    Room,
    Tenant,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.bridge_message_map_store import BridgeMessageMapStore
from switch_core.db.stores.channel_connection_notice_store import (
    ChannelConnectionNoticeStore,
)
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.room_store import NAME_SOURCE_KEY, RoomStore
from switch_core.provisioning.postgres import PostgresProvisioning
from switch_core.room_service import RoomService
from switch_core.transport.invites import InviteBus
from tests.routing import router_on

_TOLD_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


# ── Seeding ──────────────────────────────────────────────────────────────────


async def _bridge(
    session: AsyncSession,
    *,
    type: str = "slack",
    display_name: str = "Slack",
    config: dict[str, Any] | None = None,
) -> CollaborationBridge:
    client = Client(
        transport_user_id=f"@bridge-{uuid.uuid4().hex[:8]}:test",
        display_name=f"{display_name} bridge",
        type="bridge",
    )
    session.add(client)
    await session.flush()
    bridge = CollaborationBridge(
        type=type,
        display_name=display_name,
        client_id=client.id,
        status="active",
        connection_config=config if config is not None else {},
    )
    session.add(bridge)
    await session.flush()
    return bridge


async def _room(
    session: AsyncSession,
    *,
    bridge_id: str | None,
    channel_id: str | None,
    name: str = "room",
    description: str = "",
    metadata: dict[str, Any] | None = None,
    created_at: datetime | None = None,
) -> Room:
    room = Room(
        transport_room_id=f"!{uuid.uuid4().hex[:8]}:test",
        name=name,
        description=description,
        bridge_id=bridge_id,
        external_channel_id=channel_id,
        channel_type="channel_public" if channel_id is not None else None,
        metadata_=metadata,
    )
    if created_at is not None:
        room.created_at = created_at  # type: ignore[assignment]
    session.add(room)
    await session.flush()
    return room


async def _person(
    session: AsyncSession, *, bridge_id: str, platform_id: str, name: str
) -> ExternalUser:
    client = Client(
        transport_user_id=f"@{name}-{uuid.uuid4().hex[:8]}:test",
        display_name=name,
        type="user",
    )
    session.add(client)
    await session.flush()
    person = ExternalUser(
        bridge_id=bridge_id,
        external_user_id=platform_id,
        external_username=name,
        client_id=client.id,
    )
    session.add(person)
    await session.flush()
    return person


async def _user(session: AsyncSession, name: str) -> str:
    user = User(
        name=name,
        email=f"{name}-{uuid.uuid4().hex[:8]}@example.test",
        role="user",
        password_hash="x",
    )
    session.add(user)
    await session.flush()
    return user.id


async def _tenant(session_factory: async_sessionmaker[AsyncSession]) -> str:
    tenant_id = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        await session.commit()
    return tenant_id


def _mapping(
    bridge_id: str, channel_id: str, event_id: str, post_id: str | None
) -> BridgeMessageMap:
    return BridgeMessageMap(
        bridge_id=bridge_id,
        external_channel_id=channel_id,
        transport_event_id=event_id,
        external_post_id=post_id,
    )


async def _mappings(
    session_factory: async_sessionmaker[AsyncSession],
) -> set[tuple[str, str, str, str | None]]:
    async with session_factory() as session:
        rows = (await session.execute(select(BridgeMessageMap))).scalars().all()
    return {
        (r.bridge_id, r.external_channel_id, r.transport_event_id, r.external_post_id)
        for r in rows
    }


# ── RoomStore ────────────────────────────────────────────────────────────────


class TestRoomsOfTheChannelElsewhere:
    async def test_lists_other_bridges_rooms_of_the_channel_oldest_first(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        start = datetime(2026, 3, 1, tzinfo=UTC)
        async with session_factory() as session:
            asking = await _bridge(session)
            newer_app = await _bridge(session)
            older_app = await _bridge(session)
            await _room(session, bridge_id=asking.id, channel_id="C1")
            newer = await _room(
                session,
                bridge_id=newer_app.id,
                channel_id="C1",
                created_at=start + timedelta(hours=1),
            )
            older = await _room(
                session,
                bridge_id=older_app.id,
                channel_id="C1",
                created_at=start,
            )
            await _room(session, bridge_id=older_app.id, channel_id="C2")
            await _room(session, bridge_id=None, channel_id=None)
            await session.commit()

            found = await RoomStore().get_by_channel_elsewhere(session, asking.id, "C1")

        assert [room.id for room in found] == [older.id, newer.id]

    async def test_another_tenants_room_of_the_same_channel_id_is_not_listed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        other_tenant = await _tenant(session_factory)
        async with tenant_session(session_factory, other_tenant) as session:
            theirs = await _bridge(session)
            await _room(session, bridge_id=theirs.id, channel_id="C1")
            await session.commit()
        async with session_factory() as session:
            asking = await _bridge(session)
            await session.commit()

            found = await RoomStore().get_by_channel_elsewhere(session, asking.id, "C1")

        assert found == []


class TestFollowingTheConnectionName:
    async def _rename(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        name: str,
        description: str,
        metadata: dict[str, Any] | None,
    ) -> tuple[bool, Room]:
        async with session_factory() as session:
            bridge = await _bridge(session)
            room = await _room(
                session,
                bridge_id=bridge.id,
                channel_id="C1",
                name=name,
                description=description,
                metadata=metadata,
            )
            await session.commit()
            room_id = room.id

        async with session_factory() as session:
            renamed = await RoomStore().follow_connection_name(
                session,
                room_id,
                old_display_name="Old App",
                new_display_name="New App",
            )
            await session.commit()
        async with session_factory() as session:
            after = await session.get(Room, room_id)
        assert after is not None
        return renamed, after

    async def test_a_room_named_for_the_channel_takes_the_new_apps_name(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        renamed, room = await self._rename(
            session_factory,
            name="Old App: general",
            description="Auto-bridged from Old App channel #general",
            metadata={NAME_SOURCE_KEY: "channel"},
        )

        assert renamed is True
        assert room.name == "New App: general"
        assert room.description == "Auto-bridged from New App channel #general"

    async def test_a_room_from_before_name_sources_is_renamed_too(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        renamed, room = await self._rename(
            session_factory,
            name="Old App: general",
            description="Somebody wrote this",
            metadata=None,
        )

        assert renamed is True
        assert room.name == "New App: general"
        assert room.description == "Somebody wrote this"

    async def test_a_name_someone_chose_stays(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        for source in ("custom", "created"):
            renamed, room = await self._rename(
                session_factory,
                name="Old App: general",
                description="Auto-bridged from Old App channel #general",
                metadata={NAME_SOURCE_KEY: source},
            )

            assert renamed is False, source
            assert room.name == "Old App: general"
            assert room.description == "Auto-bridged from Old App channel #general"

    async def test_a_name_without_the_old_apps_prefix_stays(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        renamed, room = await self._rename(
            session_factory,
            name="Another App: general",
            description="Auto-bridged from Old App channel #general",
            metadata={NAME_SOURCE_KEY: "channel"},
        )

        assert renamed is False
        assert room.name == "Another App: general"
        assert room.description == "Auto-bridged from Old App channel #general"


# ── BridgeMessageMapStore.move_channel ───────────────────────────────────────


class TestMovingAChannelsMappings:
    async def test_moves_the_channels_rows_and_leaves_what_the_new_bridge_has(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            old = await _bridge(session)
            new = await _bridge(session)
            third = await _bridge(session)
            session.add_all(
                [
                    _mapping(old.id, "C1", "$moves", "p-moves"),
                    # Claimed for posting, not posted yet: no post id to clash.
                    _mapping(old.id, "C1", "$claimed", None),
                    _mapping(old.id, "C1", "$event-held", "p-old"),
                    _mapping(old.id, "C1", "$post-held", "p-held"),
                    _mapping(old.id, "C2", "$other-channel", "p-c2"),
                    _mapping(third.id, "C1", "$third", "p-third"),
                    _mapping(new.id, "C1", "$event-held", "p-new"),
                    _mapping(new.id, "C1", "$new-own", "p-held"),
                ]
            )
            await session.commit()

            moved = await BridgeMessageMapStore().move_channel(
                session,
                from_bridge_id=old.id,
                to_bridge_id=new.id,
                external_channel_id="C1",
            )
            await session.commit()

        assert moved == 2
        assert await _mappings(session_factory) == {
            (new.id, "C1", "$moves", "p-moves"),
            (new.id, "C1", "$claimed", None),
            (old.id, "C1", "$event-held", "p-old"),
            (old.id, "C1", "$post-held", "p-held"),
            (old.id, "C2", "$other-channel", "p-c2"),
            (third.id, "C1", "$third", "p-third"),
            (new.id, "C1", "$event-held", "p-new"),
            (new.id, "C1", "$new-own", "p-held"),
        }

    async def test_moved_rows_resolve_through_the_new_bridge(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = BridgeMessageMapStore()
        async with session_factory() as session:
            old = await _bridge(session)
            new = await _bridge(session)
            session.add(_mapping(old.id, "C1", "$root", "1700000000.000100"))
            await session.commit()

            await store.move_channel(
                session,
                from_bridge_id=old.id,
                to_bridge_id=new.id,
                external_channel_id="C1",
            )
            await session.commit()

            by_post = await store.get_by_external_post_id(
                session, new.id, "1700000000.000100"
            )
            gone = await store.get_by_external_post_id(
                session, old.id, "1700000000.000100"
            )

        assert by_post is not None and by_post.transport_event_id == "$root"
        assert gone is None


# ── ChannelConnectionNoticeStore.carry ───────────────────────────────────────


class TestCarryingTheConnectionNotice:
    async def test_a_told_channel_counts_as_told_through_the_new_bridge(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = ChannelConnectionNoticeStore()
        async with session_factory() as session:
            old = await _bridge(session)
            new = await _bridge(session)
            session.add(
                ChannelConnectionNotice(
                    bridge_id=old.id,
                    external_channel_id="C1",
                    posted_at=_TOLD_AT,
                    predates_notice=True,
                )
            )
            await session.commit()

            carried = await store.carry(
                session,
                from_bridge_id=old.id,
                to_bridge_id=new.id,
                external_channel_id="C1",
            )
            await session.commit()

            row = await store.get(session, new.id, "C1")

        assert carried is True
        assert row is not None
        assert (row.posted_at, row.predates_notice, row.tenant_id) == (
            _TOLD_AT,
            True,
            TENANT_ZERO_ID,
        )

    async def test_a_channel_never_told_stays_owed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = ChannelConnectionNoticeStore()
        async with session_factory() as session:
            old = await _bridge(session)
            new = await _bridge(session)
            # Told through a third app, which says nothing of the old one.
            third = await _bridge(session)
            session.add(
                ChannelConnectionNotice(
                    bridge_id=third.id, external_channel_id="C1", posted_at=_TOLD_AT
                )
            )
            await session.commit()

            carried = await store.carry(
                session,
                from_bridge_id=old.id,
                to_bridge_id=new.id,
                external_channel_id="C1",
            )
            await session.commit()

            assert await store.get(session, new.id, "C1") is None
        assert carried is False

    async def test_a_channel_the_new_bridge_told_already_keeps_its_record(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = ChannelConnectionNoticeStore()
        own = _TOLD_AT + timedelta(days=3)
        async with session_factory() as session:
            old = await _bridge(session)
            new = await _bridge(session)
            session.add_all(
                [
                    ChannelConnectionNotice(
                        bridge_id=old.id, external_channel_id="C1", posted_at=_TOLD_AT
                    ),
                    ChannelConnectionNotice(
                        bridge_id=new.id, external_channel_id="C1", posted_at=own
                    ),
                ]
            )
            await session.commit()

            carried = await store.carry(
                session,
                from_bridge_id=old.id,
                to_bridge_id=new.id,
                external_channel_id="C1",
            )
            await session.commit()

            row = await store.get(session, new.id, "C1")

        assert carried is True
        assert row is not None and row.posted_at == own


# ── ExternalUserStore.carry_claims ───────────────────────────────────────────


async def _claims(
    session_factory: async_sessionmaker[AsyncSession], external_user_id: str
) -> dict[str, datetime | None]:
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(ExternalUserClaim).where(
                        ExternalUserClaim.external_user_id == external_user_id
                    )
                )
            )
            .scalars()
            .all()
        )
    return {row.user_id: row.verified_at for row in rows}


class TestCarryingAccountLinks:
    async def test_links_follow_the_account_and_confirmation_only_goes_up(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        verified = _TOLD_AT
        created = _TOLD_AT - timedelta(days=30)
        async with session_factory() as session:
            old = await _bridge(session)
            new = await _bridge(session)
            source = await _person(
                session, bridge_id=old.id, platform_id="U-ALICE", name="alice"
            )
            target = await _person(
                session, bridge_id=new.id, platform_id="U-ALICE", name="alice"
            )
            confirmed = await _user(session, "confirmed")
            unconfirmed = await _user(session, "unconfirmed")
            kept = await _user(session, "kept")
            upgraded = await _user(session, "upgraded")
            later = verified + timedelta(days=1)
            session.add_all(
                [
                    ExternalUserClaim(
                        external_user_id=source.id,
                        user_id=confirmed,
                        created_at=created,
                        verified_at=verified,
                    ),
                    ExternalUserClaim(
                        external_user_id=source.id,
                        user_id=unconfirmed,
                        verified_at=None,
                    ),
                    ExternalUserClaim(
                        external_user_id=source.id, user_id=kept, verified_at=None
                    ),
                    ExternalUserClaim(
                        external_user_id=target.id, user_id=kept, verified_at=later
                    ),
                    ExternalUserClaim(
                        external_user_id=source.id,
                        user_id=upgraded,
                        verified_at=verified,
                    ),
                    ExternalUserClaim(
                        external_user_id=target.id, user_id=upgraded, verified_at=None
                    ),
                ]
            )
            await session.commit()

            carried = await ExternalUserStore().carry_claims(
                session,
                from_external_user_id=source.id,
                to_external_user_id=target.id,
            )
            await session.commit()

            copied = await session.get(
                ExternalUserClaim,
                {"external_user_id": target.id, "user_id": confirmed},
            )

        assert sorted(carried) == sorted([confirmed, unconfirmed, upgraded])
        assert await _claims(session_factory, target.id) == {
            confirmed: verified,
            unconfirmed: None,
            kept: later,
            upgraded: verified,
        }
        assert copied is not None and copied.created_at == created
        # The old account keeps its own links.
        assert set(await _claims(session_factory, source.id)) == {
            confirmed,
            unconfirmed,
            kept,
            upgraded,
        }

    async def test_another_tenants_links_are_not_carried(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        other_tenant = await _tenant(session_factory)
        async with session_factory() as session:
            someone = await _user(session, "someone")
            await session.commit()
        async with tenant_session(session_factory, other_tenant) as session:
            theirs = await _bridge(session)
            source = await _person(
                session, bridge_id=theirs.id, platform_id="U-X", name="x"
            )
            session.add(
                ExternalUserClaim(
                    external_user_id=source.id, user_id=someone, verified_at=_TOLD_AT
                )
            )
            await session.commit()
        async with session_factory() as session:
            ours = await _bridge(session)
            target = await _person(
                session, bridge_id=ours.id, platform_id="U-X", name="x"
            )
            await session.commit()

            carried = await ExternalUserStore().carry_claims(
                session,
                from_external_user_id=source.id,
                to_external_user_id=target.id,
            )
            await session.commit()

        assert carried == []
        assert await _claims(session_factory, target.id) == {}


# ── RoomService ──────────────────────────────────────────────────────────────


class _Adapter:
    platform_name = "Slack"
    private_channel_needs_owner = False
    checks_channel_membership = False

    def __init__(self, scope: set[str]) -> None:
        self.scope = frozenset(scope)
        self.calls: list[tuple[Any, ...]] = []

    def channel_scope(self) -> frozenset[str]:
        return self.scope

    @classmethod
    def configured_channel_scope(cls, connection_config: Any) -> frozenset[str]:
        return SlackAdapter.configured_channel_scope(connection_config)

    async def require_bindable_channel(self, channel_id: str) -> None:
        self.calls.append(("require_bindable", channel_id))

    async def check_channel_usable(self, channel_id: str) -> None:
        self.calls.append(("check_usable", channel_id))

    async def get_channel_type(self, channel_id: str) -> str:
        return "channel_public"

    async def ensure_channel_subscriptions(
        self, channels: list[tuple[str, str]]
    ) -> None:
        self.calls.append(("ensure_capture", list(channels)))

    async def add_agents_to_channel(
        self, channel_id: str, agent_names: list[str]
    ) -> None:
        self.calls.append(("add_agents", channel_id, list(agent_names)))


class _Core:
    """A running bridge: its adapter's scope, the mappings it was told of,
    and the connection notices it posted, claimed through the real store as
    `CollaborationCore.announce_connection` claims them."""

    bridge_type = "slack"

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        bridge: CollaborationBridge,
        consumer_handle: str,
        scope: set[str],
    ) -> None:
        self._session_factory = session_factory
        self.bridge_id = bridge.id
        self.tenant_id = bridge.tenant_id
        self._workspace_consumer_transport_user_id = consumer_handle
        self.adapter = _Adapter(scope)
        self.mappings: list[tuple[Any, ...]] = []
        self.notices: list[str] = []

    def begin_provisioning(self, external_channel_id: str) -> None:
        return None

    def end_provisioning(self, external_channel_id: str) -> None:
        return None

    def add_room_mapping(
        self,
        room_id: str,
        transport_room_id: str,
        external_channel_id: str,
        tenant_id: str,
    ) -> None:
        self.mappings.append(("add", room_id, external_channel_id))

    def remove_room_mapping(self, room_id: str, transport_room_id: str) -> None:
        self.mappings.append(("remove", room_id))

    async def announce_connection(self, channel_id: str) -> bool:
        async with tenant_session(self._session_factory, self.tenant_id) as session:
            if not await ChannelConnectionNoticeStore().claim(
                session, self.bridge_id, channel_id
            ):
                return False
            self.notices.append(channel_id)
            await session.commit()
        return True


class _Lifecycle:
    def __init__(self, bridges: dict[str, _Core]) -> None:
        self._bridges = bridges
        self.rooms_changed_for: list[str] = []

    def get(self, bridge_id: str) -> _Core | None:
        return self._bridges.get(bridge_id)

    def rooms_changed(self, bridge_id: str) -> None:
        self.rooms_changed_for.append(bridge_id)

    def channel_creation_blocker(
        self, bridge_type: str, connection_config: object
    ) -> str | None:
        return None

    def typed_commands(self, bridge_type: str, connection_config: object) -> dict:
        return {}


def _service(
    session_factory: async_sessionmaker[AsyncSession], lifecycle: _Lifecycle
) -> tuple[RoomService, list[str]]:
    service = object.__new__(RoomService)
    service._session_factory = session_factory
    service._room_store = RoomStore()
    service._agent_store = AgentStore()
    service._collab_lifecycle = lifecycle  # type: ignore[assignment]
    service._collab_bridge_store = CollaborationBridgeStore()
    service._provisioning = PostgresProvisioning(
        session_factory=session_factory,
        room_store=RoomStore(),
        client_store=ClientStore(),
        router=router_on(session_factory),
        invites=InviteBus(),
    )
    service._telemetry = None
    changed: list[str] = []
    service.on_room_changed(
        lambda tenant_id, room_id, _clients: changed.append(room_id),
        lambda tenant_id, room_ids: changed.extend(room_ids),
    )
    return service, changed


async def _handle(session: AsyncSession, bridge: CollaborationBridge) -> str:
    client = await session.get(Client, bridge.client_id)
    assert client is not None
    return client.transport_user_id


async def _is_member(
    session_factory: async_sessionmaker[AsyncSession], client_id: str, room_id: str
) -> bool:
    async with session_factory() as session:
        row = await session.get(
            ClientRoom, {"client_id": client_id, "room_id": room_id}
        )
    return row is not None


async def _departures(
    session_factory: async_sessionmaker[AsyncSession], room_id: str
) -> list[str]:
    async with session_factory() as session:
        rows = await MessageStore().list_for_room(
            session, room_id, after_seq=0, limit=100
        )
    return [
        str((row.content or {}).get("displayname"))
        for row in rows
        if (row.content or {}).get("membership") == "leave"
    ]


class TestFindingTheRoomThroughAnotherApp:
    async def _seed(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        other_type: str = "slack",
        other_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with session_factory() as session:
            asking = await _bridge(session, config={"workspace_id": "E1"})
            other = await _bridge(
                session,
                type=other_type,
                config=other_config
                if other_config is not None
                else {"workspace_id": "T1"},
            )
            room = await _room(session, bridge_id=other.id, channel_id="C1")
            await session.commit()
            return {
                "asking": asking,
                "asking_handle": await _handle(session, asking),
                "other": other,
                "other_handle": await _handle(session, other),
                "room_id": room.id,
            }

    async def test_finds_the_room_a_running_app_of_the_same_org_holds(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory)
        lifecycle = _Lifecycle(
            {
                seeded["asking"].id: _Core(
                    session_factory,
                    seeded["asking"],
                    seeded["asking_handle"],
                    {"E1", "T1", "T2"},
                ),
                seeded["other"].id: _Core(
                    session_factory, seeded["other"], seeded["other_handle"], {"E1"}
                ),
            }
        )
        service, _ = _service(session_factory, lifecycle)

        found = await service.room_for_channel_elsewhere(seeded["asking"].id, "C1")

        assert found is not None and found.id == seeded["room_id"]
        assert (
            await service.room_for_channel_elsewhere(seeded["asking"].id, "C2") is None
        )

    async def test_reads_a_stopped_apps_saved_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory, other_config={"workspace_id": "T2"})
        asking = _Core(
            session_factory, seeded["asking"], seeded["asking_handle"], {"E1", "T2"}
        )
        service, _ = _service(session_factory, _Lifecycle({asking.bridge_id: asking}))

        found = await service.room_for_channel_elsewhere(asking.bridge_id, "C1")

        assert found is not None and found.id == seeded["room_id"]

    async def test_a_stopped_app_of_another_workspace_is_not_the_same_channel(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory, other_config={"workspace_id": "T9"})
        asking = _Core(
            session_factory, seeded["asking"], seeded["asking_handle"], {"E1", "T2"}
        )
        service, _ = _service(session_factory, _Lifecycle({asking.bridge_id: asking}))

        assert await service.room_for_channel_elsewhere(asking.bridge_id, "C1") is None

    async def test_a_running_app_whose_scope_is_disjoint_is_not_the_same_channel(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory)
        asking = _Core(
            session_factory, seeded["asking"], seeded["asking_handle"], {"T1"}
        )
        other = _Core(session_factory, seeded["other"], seeded["other_handle"], {"T9"})
        service, _ = _service(
            session_factory,
            _Lifecycle({asking.bridge_id: asking, other.bridge_id: other}),
        )

        assert await service.room_for_channel_elsewhere(asking.bridge_id, "C1") is None

    async def test_another_platforms_room_of_the_same_channel_id_is_not_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(
            session_factory,
            other_type="mattermost",
            other_config={"workspace_id": "E1"},
        )
        asking = _Core(
            session_factory, seeded["asking"], seeded["asking_handle"], {"E1", "T1"}
        )
        service, _ = _service(session_factory, _Lifecycle({asking.bridge_id: asking}))

        assert await service.room_for_channel_elsewhere(asking.bridge_id, "C1") is None

    async def test_a_platform_that_shares_no_channel_ids_finds_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory)
        asking = _Core(
            session_factory, seeded["asking"], seeded["asking_handle"], set()
        )
        other = _Core(session_factory, seeded["other"], seeded["other_handle"], set())
        service, _ = _service(
            session_factory,
            _Lifecycle({asking.bridge_id: asking, other.bridge_id: other}),
        )

        assert await service.room_for_channel_elsewhere(asking.bridge_id, "C1") is None

    async def test_an_app_not_running_here_finds_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory)
        service, _ = _service(session_factory, _Lifecycle({}))

        assert (
            await service.room_for_channel_elsewhere(seeded["asking"].id, "C1") is None
        )

    async def test_the_oldest_of_several_is_taken(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory)
        async with session_factory() as session:
            third = await _bridge(session, config={"workspace_id": "E1"})
            await session.execute(
                Room.__table__.update()
                .where(Room.id == seeded["room_id"])
                .values(created_at=datetime(2026, 1, 1, tzinfo=UTC))
            )
            await _room(
                session,
                bridge_id=third.id,
                channel_id="C1",
                created_at=datetime(2026, 2, 1, tzinfo=UTC),
            )
            await session.commit()
        asking = _Core(
            session_factory, seeded["asking"], seeded["asking_handle"], {"E1", "T1"}
        )
        service, _ = _service(session_factory, _Lifecycle({asking.bridge_id: asking}))

        found = await service.room_for_channel_elsewhere(asking.bridge_id, "C1")

        assert found is not None and found.id == seeded["room_id"]


class TestTakingTheRoomOver:
    async def _seed(
        self, session_factory: async_sessionmaker[AsyncSession], *, told: bool
    ) -> dict[str, Any]:
        """A room of channel C1 through the old app, named after it there,
        with Alice in it through the old app and Carol already through the
        new one; the old app's post of its first message mapped."""
        async with session_factory() as session:
            old = await _bridge(
                session, display_name="Old App", config={"workspace_id": "T1"}
            )
            new = await _bridge(
                session, display_name="New App", config={"workspace_id": "E1"}
            )
            room = await _room(
                session,
                bridge_id=old.id,
                channel_id="C1",
                name="Old App: general",
                description="Auto-bridged from Old App channel #general",
                metadata={NAME_SOURCE_KEY: "channel"},
            )
            alice = await _person(
                session, bridge_id=old.id, platform_id="U-ALICE", name="alice"
            )
            carol = await _person(
                session, bridge_id=new.id, platform_id="U-CAROL", name="carol"
            )
            session.add(_mapping(old.id, "C1", "$root", "1700000000.000100"))
            if told:
                session.add(
                    ChannelConnectionNotice(
                        bridge_id=old.id, external_channel_id="C1", posted_at=_TOLD_AT
                    )
                )
            await session.commit()
            seeded = {
                "old": old,
                "old_handle": await _handle(session, old),
                "new": new,
                "new_handle": await _handle(session, new),
                "room_id": room.id,
                "transport_room_id": room.transport_room_id,
                "alice": alice,
                "carol": carol,
            }
            alice_client = await session.get(Client, alice.client_id)
            carol_client = await session.get(Client, carol.client_id)
            assert alice_client is not None and carol_client is not None
            seeded["alice_handle"] = alice_client.transport_user_id
            seeded["carol_handle"] = carol_client.transport_user_id
        return seeded

    def _cores(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        seeded: dict[str, Any],
    ) -> tuple[_Core, _Core]:
        old = _Core(session_factory, seeded["old"], seeded["old_handle"], {"T1", "E1"})
        new = _Core(
            session_factory, seeded["new"], seeded["new_handle"], {"E1", "T1", "T2"}
        )
        return old, new

    async def _members(
        self, service: RoomService, seeded: dict[str, Any], *handles: str
    ) -> None:
        for handle in handles:
            await service._provisioning.invite_to_room(
                seeded["transport_room_id"], handle
            )

    async def test_the_room_moves_with_its_threads_name_and_notice(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory, told=True)
        old_core, new_core = self._cores(session_factory, seeded)
        lifecycle = _Lifecycle(
            {old_core.bridge_id: old_core, new_core.bridge_id: new_core}
        )
        service, changed = _service(session_factory, lifecycle)
        await self._members(
            service,
            seeded,
            seeded["old_handle"],
            seeded["alice_handle"],
            seeded["carol_handle"],
        )

        found = await service.room_for_channel_elsewhere(new_core.bridge_id, "C1")
        assert found is not None and found.id == seeded["room_id"]
        taken = await service.take_over_room(
            seeded["room_id"], bridge_id=new_core.bridge_id
        )

        async with session_factory() as session:
            room = await session.get(Room, seeded["room_id"])
            notice = await ChannelConnectionNoticeStore().get(
                session, new_core.bridge_id, "C1"
            )
        assert room is not None
        assert (room.bridge_id, room.external_channel_id) == (
            new_core.bridge_id,
            "C1",
        )
        assert room.name == "New App: general"
        assert room.description == "Auto-bridged from New App channel #general"
        assert await _mappings(session_factory) == {
            (new_core.bridge_id, "C1", "$root", "1700000000.000100")
        }
        # Told through the old app, so not told again through the new one.
        assert new_core.notices == []
        assert notice is not None and notice.posted_at == _TOLD_AT
        assert ("add", seeded["room_id"], "C1") in new_core.mappings
        assert ("remove", seeded["room_id"]) in old_core.mappings
        assert seeded["room_id"] in changed
        async with session_factory() as session:
            new_consumer = await session.get(Client, seeded["new"].client_id)
            old_consumer = await session.get(Client, seeded["old"].client_id)
        assert new_consumer is not None and old_consumer is not None
        assert await _is_member(session_factory, new_consumer.id, seeded["room_id"])
        assert not await _is_member(session_factory, old_consumer.id, seeded["room_id"])

        assert taken.complete is True
        # Only the people the old app had in the room are left to carry.
        assert [person.id for person in taken.people] == [seeded["alice"].id]
        assert (taken.from_bridge_id, taken.from_display_name) == (
            old_core.bridge_id,
            "Old App",
        )
        assert (taken.room_id, taken.transport_room_id, taken.tenant_id) == (
            seeded["room_id"],
            seeded["transport_room_id"],
            TENANT_ZERO_ID,
        )

    async def test_the_old_app_lets_go_as_the_new_one_takes_the_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Both apps get every post in the channel: the room is never mapped by
        both while the rest of the move is awaited, or it would take a post
        sent meanwhile twice."""
        seeded = await self._seed(session_factory, told=True)
        old_core, new_core = self._cores(session_factory, seeded)
        service, _ = _service(
            session_factory,
            _Lifecycle({old_core.bridge_id: old_core, new_core.bridge_id: new_core}),
        )
        steps: list[tuple[Any, ...]] = []
        old_core.mappings = new_core.mappings = steps
        announce = new_core.announce_connection

        async def announce_noting(channel_id: str) -> bool:
            steps.append(("announce", channel_id))
            return await announce(channel_id)

        new_core.announce_connection = announce_noting  # type: ignore[method-assign]

        await service.take_over_room(seeded["room_id"], bridge_id=new_core.bridge_id)

        assert steps == [
            ("add", seeded["room_id"], "C1"),
            ("remove", seeded["room_id"]),
            ("announce", "C1"),
        ]

    async def test_a_move_failing_once_the_room_is_bound_still_finishes(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory, told=True)
        old_core, new_core = self._cores(session_factory, seeded)
        service, _ = _service(
            session_factory,
            _Lifecycle({old_core.bridge_id: old_core, new_core.bridge_id: new_core}),
        )

        async def refuse(channel_id: str, agent_names: list[str]) -> None:
            raise RuntimeError("Slack refused")

        new_core.adapter.add_agents_to_channel = refuse  # type: ignore[method-assign]
        await self._members(service, seeded, seeded["alice_handle"])

        taken = await service.take_over_room(
            seeded["room_id"], bridge_id=new_core.bridge_id
        )

        async with session_factory() as session:
            room = await session.get(Room, seeded["room_id"])
        assert room is not None
        assert room.bridge_id == new_core.bridge_id
        assert room.name == "New App: general"
        assert await _mappings(session_factory) == {
            (new_core.bridge_id, "C1", "$root", "1700000000.000100")
        }
        assert taken.complete is False
        assert [person.id for person in taken.people] == [seeded["alice"].id]

    async def test_a_move_refused_before_the_room_is_bound_leaves_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory, told=True)
        old_core, new_core = self._cores(session_factory, seeded)
        service, _ = _service(
            session_factory,
            _Lifecycle({old_core.bridge_id: old_core, new_core.bridge_id: new_core}),
        )

        async def refuse(channel_id: str) -> None:
            raise ValueError("not this app's channel")

        new_core.adapter.require_bindable_channel = refuse  # type: ignore[method-assign]

        with pytest.raises(ValueError, match="not this app's channel"):
            await service.take_over_room(
                seeded["room_id"], bridge_id=new_core.bridge_id
            )

        async with session_factory() as session:
            room = await session.get(Room, seeded["room_id"])
        assert room is not None
        assert (room.bridge_id, room.name) == (old_core.bridge_id, "Old App: general")
        assert await _mappings(session_factory) == {
            (old_core.bridge_id, "C1", "$root", "1700000000.000100")
        }

    async def test_a_channel_never_told_is_told_through_the_new_app(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory, told=False)
        old_core, new_core = self._cores(session_factory, seeded)
        service, _ = _service(
            session_factory,
            _Lifecycle({old_core.bridge_id: old_core, new_core.bridge_id: new_core}),
        )

        await service.take_over_room(seeded["room_id"], bridge_id=new_core.bridge_id)

        assert new_core.notices == ["C1"]

    async def test_the_old_apps_people_leave_without_a_departure(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory, told=True)
        old_core, new_core = self._cores(session_factory, seeded)
        service, changed = _service(
            session_factory,
            _Lifecycle({old_core.bridge_id: old_core, new_core.bridge_id: new_core}),
        )
        await self._members(
            service, seeded, seeded["alice_handle"], seeded["carol_handle"]
        )
        taken = await service.take_over_room(
            seeded["room_id"], bridge_id=new_core.bridge_id
        )
        changed.clear()

        removed = await service.let_go_of_people(
            seeded["room_id"], bridge_id=taken.from_bridge_id
        )

        assert removed == 1
        assert not await _is_member(
            session_factory, seeded["alice"].client_id, seeded["room_id"]
        )
        assert await _is_member(
            session_factory, seeded["carol"].client_id, seeded["room_id"]
        )
        assert "alice" not in await _departures(session_factory, seeded["room_id"])
        assert changed == [seeded["room_id"]]

        # Let go twice, nobody is left to take out.
        changed.clear()
        assert (
            await service.let_go_of_people(
                seeded["room_id"], bridge_id=taken.from_bridge_id
            )
            == 0
        )
        assert changed == []

    async def test_someone_the_old_app_added_during_the_move_leaves_too(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The old app read the channel as its own before the move and added
        someone after the people to carry were read: they go as well."""
        seeded = await self._seed(session_factory, told=True)
        old_core, new_core = self._cores(session_factory, seeded)
        service, _ = _service(
            session_factory,
            _Lifecycle({old_core.bridge_id: old_core, new_core.bridge_id: new_core}),
        )
        await self._members(service, seeded, seeded["alice_handle"])
        taken = await service.take_over_room(
            seeded["room_id"], bridge_id=new_core.bridge_id
        )
        async with session_factory() as session:
            late = await _person(
                session,
                bridge_id=seeded["old"].id,
                platform_id="U-NEWAPP",
                name="agent_switch",
            )
            await session.commit()
            late_client = await session.get(Client, late.client_id)
        assert late_client is not None
        await self._members(service, seeded, late_client.transport_user_id)
        assert [p.external_user_id for p in taken.people] == ["U-ALICE"]

        removed = await service.let_go_of_people(
            seeded["room_id"], bridge_id=taken.from_bridge_id
        )

        assert removed == 2
        for person in (seeded["alice"], late):
            assert not await _is_member(
                session_factory, person.client_id, seeded["room_id"]
            )

    async def test_it_refuses_to_let_go_of_the_rooms_own_connection(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        seeded = await self._seed(session_factory, told=True)
        old_core, new_core = self._cores(session_factory, seeded)
        service, _ = _service(
            session_factory,
            _Lifecycle({old_core.bridge_id: old_core, new_core.bridge_id: new_core}),
        )
        await self._members(service, seeded, seeded["alice_handle"])

        with pytest.raises(ValueError, match="still bound"):
            await service.let_go_of_people(
                seeded["room_id"], bridge_id=seeded["old"].id
            )

        assert await _is_member(
            session_factory, seeded["alice"].client_id, seeded["room_id"]
        )

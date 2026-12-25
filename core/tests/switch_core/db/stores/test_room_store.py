from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.authz import Principal
from switch_core.db.models import (
    Agent,
    ApiKey,
    Client,
    CollaborationBridge,
    Package,
    Reference,
    Room,
    Task,
    Tenant,
    TenantNotBoundError,
    User,
    room_agents,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.package_store import PackageStore
from switch_core.db.stores.reference_store import ReferenceStore
from switch_core.db.stores.room_store import (
    RoomStore,
    open_to_workspace,
    readable_by,
    visible_to_agent,
)
from switch_core.tenant_context import no_tenant, tenant_scope


async def _make_room(session: AsyncSession, transport_room_id: str) -> Room:
    room = Room(
        transport_room_id=transport_room_id,
        name=transport_room_id,
        description="test room",
    )
    session.add(room)
    await session.flush()
    return room


async def _make_agent(session: AsyncSession, user_id: str) -> Agent:
    api_key = ApiKey(
        user_id=user_id,
        key_hash="hash-member",
        encrypted_key="enc",
        label="member",
        type="agent",
    )
    client = Client(
        transport_user_id="@member:test.local", display_name="member", type="agent"
    )
    session.add_all([api_key, client])
    await session.flush()
    agent = Agent(
        name="member",
        description="member",
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={"connection_model": "always_on"},
        client_id=client.id,
        api_key_id=api_key.id,
    )
    session.add(agent)
    await session.flush()
    return agent


class TestGetByTransportRoomIdMultiTenant:
    """`Room.matrix_room_id` is unique per tenant
    (`uq_rooms_tenant_matrix_room_id`), not globally — two tenants may each
    have a room bound to the same transport room id. Before scoping the read,
    an unfiltered `get_by_matrix_room_id` matched both rows and raised
    `MultipleResultsFound` out of every inbound-event path that resolves the
    room this way (provisioning, the Postgres transport, admin commands).

    Each tenant gets its own session, opened inside its own binding with
    `tenant_session`, for both the arrangement and the read back. A session's
    transaction is stamped with whatever tenant was bound when it began —
    `set_config` rides `after_begin`, issued once — so entering
    `tenant_scope(other_tenant)` around statements on the session already open
    for tenant zero would rebind the contextvar without moving what Postgres
    was told, and the two would disagree from that statement on.
    """

    async def test_returns_the_bound_tenants_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = RoomStore()
        other_tenant = f"tenant-{uuid.uuid4().hex[:8]}"
        shared_transport_room_id = "!shared:switch.local"

        async with session_factory() as session:
            session.add(Tenant(id=other_tenant, slug=other_tenant, name=other_tenant))
            await session.flush()
            own_id = (await _make_room(session, shared_transport_room_id)).id
            await session.commit()

        async with tenant_session(session_factory, other_tenant) as other_session:
            other_id = (await _make_room(other_session, shared_transport_room_id)).id
            await other_session.commit()

        async with session_factory() as verify:
            result = await store.get_by_transport_room_id(
                verify, shared_transport_room_id
            )
            assert result is not None
            assert result.id == own_id

        async with tenant_session(session_factory, other_tenant) as verify:
            result = await store.get_by_transport_room_id(
                verify, shared_transport_room_id
            )
            assert result is not None
            assert result.id == other_id


class TestGetByTransportRoomIdRequiresATenant:
    """No caller left reaches `get_by_matrix_room_id` with nothing bound
    (CHOO-2623): `PostgresTransport` and the two `Actor` subclasses carry
    their own tenant, and `PostgresProvisioning` is only ever invoked from
    inside a `tenant_scope` bound to the room it acts on. An unfiltered
    fallback for "nothing bound" therefore has no legitimate caller left to
    serve — only a forgotten bind, which two tenants sharing a
    `matrix_room_id` turn into `MultipleResultsFound` instead of `Room | None`.
    Refusing outright, the same as `ClientStore.get_by_matrix_user_id`, turns
    that into a clear, immediate error instead.
    """

    @pytest.mark.no_ambient_tenant
    async def test_raises_rather_than_matching_two_tenants_rooms(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = RoomStore()
        tenant_a = f"tenant-{uuid.uuid4().hex[:8]}"
        tenant_b = f"tenant-{uuid.uuid4().hex[:8]}"
        shared_transport_room_id = "!shared-unbound:switch.local"

        async with session_factory() as session:
            session.add_all(
                [
                    Tenant(id=tenant_a, slug=tenant_a, name=tenant_a),
                    Tenant(id=tenant_b, slug=tenant_b, name=tenant_b),
                ]
            )
            await session.commit()

        async with tenant_session(session_factory, tenant_a) as session:
            await _make_room(session, shared_transport_room_id)
            await session.commit()

        async with tenant_session(session_factory, tenant_b) as session:
            await _make_room(session, shared_transport_room_id)
            await session.commit()

        async with session_factory() as verify:
            with pytest.raises(TenantNotBoundError):
                await store.get_by_transport_room_id(verify, shared_transport_room_id)


class TestDelete:
    async def test_deletes_a_room_with_what_hangs_off_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        packages, references = PackageStore(), ReferenceStore()
        async with session_factory() as session:
            owner = User(name="owner", email="owner@example.com", role="admin")
            session.add(owner)
            await session.flush()
            room = await _make_room(session, "!attached:switch.local")
            package = await packages.create(
                session,
                Package(
                    owner_id=owner.id,
                    read_visibility="private",
                    write_visibility="private",
                    name="pkg",
                    description="d",
                    instructions="i",
                ),
            )
            reference = await references.create(
                session,
                Reference(
                    owner_id=owner.id,
                    read_visibility="private",
                    write_visibility="private",
                    type="url",
                    name="ref",
                    description="d",
                    instructions="i",
                    value={"url": "https://example.com"},
                ),
            )
            await packages.attach_to_room(session, room.id, package.id)
            await references.attach_to_room(session, room.id, reference.id)
            agent = await _make_agent(session, owner.id)
            await session.execute(
                insert(room_agents).values(room_id=room.id, agent_id=agent.id)
            )
            session.add(
                Task(
                    room_id=room.id,
                    requester_agent_id=agent.id,
                    performer_agent_id=agent.id,
                    summary="s",
                    description="d",
                    status="pending",
                )
            )
            await session.commit()
            room_id, package_id, reference_id = room.id, package.id, reference.id
            agent_id = agent.id

        async with session_factory() as session:
            await RoomStore().delete(session, room_id)
            await session.commit()

        async with session_factory() as session:
            assert await session.get(Room, room_id) is None
            assert await packages.get(session, package_id) is not None
            assert await session.get(Reference, reference_id) is not None
            assert await session.get(Agent, agent_id) is not None
            tasks = await session.execute(select(Task).where(Task.room_id == room_id))
            assert tasks.scalars().all() == []


class TestAddAgents:
    async def test_two_concurrent_adds_of_one_agent_both_succeed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = RoomStore()
        async with session_factory() as session:
            owner = User(name="owner", email="owner@example.com", role="admin")
            session.add(owner)
            await session.flush()
            room = await _make_room(session, "!double-add:switch.local")
            agent = await _make_agent(session, owner.id)
            await session.commit()

        async with session_factory() as first, session_factory() as second:
            await store.add_agents(first, room.id, [agent.id])
            # Waits on the first's uncommitted row, then finds it there.
            racing = asyncio.create_task(store.add_agents(second, room.id, [agent.id]))
            await asyncio.sleep(0.2)
            assert not racing.done()
            await first.commit()
            await racing
            await second.commit()

        async with session_factory() as session:
            assert await store.get_agent_ids(session, room.id) == [agent.id]


class TestCountByBridge:
    async def test_counts_the_bridges_rooms_that_are_not_archived(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = RoomStore()
        async with session_factory() as session:
            bridge_ids = []
            for name in ("slack", "discord"):
                client = Client(
                    transport_user_id=f"@{name}-bridge:test.local",
                    display_name=name,
                    type="collaboration_bridge",
                )
                session.add(client)
                await session.flush()
                bridge = CollaborationBridge(
                    type=name, display_name=name, client_id=client.id, status="active"
                )
                session.add(bridge)
                await session.flush()
                bridge_ids.append(bridge.id)
            slack, discord = bridge_ids

            for transport_room_id, bridge_id, archived in [
                ("!live-1:test.local", slack, False),
                ("!live-2:test.local", slack, False),
                ("!archived:test.local", slack, True),
                ("!other-bridge:test.local", discord, False),
                ("!unbridged:test.local", None, False),
            ]:
                room = await _make_room(session, transport_room_id)
                room.bridge_id = bridge_id
                room.archived_at = datetime.now(UTC) if archived else None
            await session.flush()

            assert await store.count_by_bridge(session, slack) == 2
            assert await store.count_by_bridge(session, discord) == 1


class TestTouchAgentConnected:
    """When an agent last used a room: written on connect, at most every ten
    minutes, and only for a room the agent is in."""

    async def test_it_records_a_use_and_skips_a_reconnect_within_the_window(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = RoomStore()

        async def used(room_id: str, agent_id: str) -> datetime | None:
            async with session_factory() as session:
                return await session.scalar(
                    select(room_agents.c.last_connected_at).where(
                        room_agents.c.room_id == room_id,
                        room_agents.c.agent_id == agent_id,
                    )
                )

        async with session_factory() as session:
            user = User(
                name="toucher", email="toucher@test", role="user", password_hash="x"
            )
            session.add(user)
            await session.flush()
            agent = await _make_agent(session, user.id)
            room = await _make_room(session, f"!touch-{uuid.uuid4().hex[:6]}:test")
            elsewhere = await _make_room(session, f"!away-{uuid.uuid4().hex[:6]}:test")
            await store.add_agents(session, room.id, [agent.id])
            await session.commit()
        assert await used(room.id, agent.id) is None

        async with session_factory() as session:
            await store.touch_agent_connected(session, room.id, agent.id)
            # Not a member: no row, and none made.
            await store.touch_agent_connected(session, elsewhere.id, agent.id)
            await session.commit()
        first = await used(room.id, agent.id)
        assert first is not None
        async with session_factory() as session:
            rows = await session.scalar(
                select(func.count()).where(room_agents.c.room_id == elsewhere.id)
            )
        assert rows == 0

        async with session_factory() as session:
            await store.touch_agent_connected(session, room.id, agent.id)
            await session.commit()
        assert await used(room.id, agent.id) == first

        stale = first - store.LAST_CONNECTED_GRANULARITY - timedelta(seconds=1)
        async with session_factory() as session:
            await session.execute(
                update(room_agents)
                .where(room_agents.c.room_id == room.id)
                .values(last_connected_at=stale)
            )
            await store.touch_agent_connected(session, room.id, agent.id)
            await session.commit()
        refreshed = await used(room.id, agent.id)
        assert refreshed is not None and refreshed > first

    async def test_a_touch_in_another_workspace_writes_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        other = f"touch-{uuid.uuid4().hex[:8]}"
        async with session_factory() as session:
            session.add(Tenant(id=other, slug=other, name=other))
            user = User(
                name="toucher2", email="toucher2@test", role="user", password_hash="x"
            )
            session.add(user)
            await session.flush()
            agent = await _make_agent(session, user.id)
            room = await _make_room(session, f"!touch2-{uuid.uuid4().hex[:6]}:test")
            await RoomStore().add_agents(session, room.id, [agent.id])
            await session.commit()

        # The same room and agent ids, asked while bound to another workspace.
        async with tenant_session(session_factory, other) as session:
            await RoomStore().touch_agent_connected(session, room.id, agent.id)
            await session.commit()

        async with session_factory() as session:
            used = await session.scalar(
                select(room_agents.c.last_connected_at).where(
                    room_agents.c.room_id == room.id,
                    room_agents.c.agent_id == agent.id,
                )
            )
        assert used is None


class TestRoomStoreQueryTenantScoping:
    async def test_visibility_predicates_and_listings_require_bound_tenant(
        self,
    ) -> None:
        store = RoomStore()
        mock_session = AsyncMock()
        reader = Principal("user-1", is_admin=False, is_operator=False)
        operator = Principal("op-1", is_admin=True, is_operator=True)

        with no_tenant():
            with pytest.raises(TenantNotBoundError):
                open_to_workspace()
            with pytest.raises(TenantNotBoundError):
                readable_by(reader)
            with pytest.raises(TenantNotBoundError):
                readable_by(operator)
            with pytest.raises(TenantNotBoundError):
                visible_to_agent(reader, agent_id="agent-1")
            with pytest.raises(TenantNotBoundError):
                visible_to_agent(operator, agent_id="agent-1")
            with pytest.raises(TenantNotBoundError):
                await store.get_all(mock_session)
            with pytest.raises(TenantNotBoundError):
                await store.get_all(mock_session, include_archived=True)
            with pytest.raises(TenantNotBoundError):
                await store.list_readable(mock_session, reader)
            with pytest.raises(TenantNotBoundError):
                await store.page_readable(
                    mock_session,
                    reader,
                    include_archived=False,
                    search=None,
                    after=None,
                    limit=10,
                )
            with pytest.raises(TenantNotBoundError):
                await store.page_all(
                    mock_session,
                    include_archived=False,
                    name_contains=None,
                    limit=10,
                    after=None,
                    reader=reader,
                    member_agent_id="agent-1",
                )
            with pytest.raises(TenantNotBoundError):
                await store.list_visible_to_agent(
                    mock_session,
                    reader=reader,
                    member_agent_id="agent-1",
                    include_archived=False,
                )
            with pytest.raises(TenantNotBoundError):
                await store.visible_room_ids(
                    mock_session, ["room-1"], readable_by(operator)
                )
            with pytest.raises(TenantNotBoundError):
                await store.visible_names(
                    mock_session, ["room-1"], readable_by(operator)
                )
            with pytest.raises(TenantNotBoundError):
                await store.involved_room_ids(mock_session, "user-1", ["room-1"])
            with pytest.raises(TenantNotBoundError):
                await store.person_room_ids(mock_session, "user-1", ["room-1"])
            with pytest.raises(TenantNotBoundError):
                await store.last_message_at(mock_session, ["room-1"])
            with pytest.raises(TenantNotBoundError):
                await store.admin_room_ids(mock_session, "user-1", ["room-1"])
            with pytest.raises(TenantNotBoundError):
                await store.rooms_of_agents(
                    mock_session, ["agent-1"], readable_by(operator)
                )
        mock_session.execute.assert_not_called()

    async def test_visibility_predicates_and_listings_filter_by_bound_tenant(
        self,
    ) -> None:
        store = RoomStore()
        mock_session = AsyncMock()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_result.tuples.return_value = []
        mock_result.all.return_value = []
        mock_session.execute.return_value = mock_result

        reader = Principal("user-1", is_admin=False, is_operator=False)
        ownerless = Principal(None, is_admin=False, is_operator=False)
        operator = Principal("op-1", is_admin=True, is_operator=True)

        with tenant_scope("tenant-abc"):
            open_compiled = str(
                open_to_workspace().compile(compile_kwargs={"literal_binds": True})
            )
            assert "rooms.tenant_id = 'tenant-abc'" in open_compiled

            operator_readable_compiled = str(
                readable_by(operator).compile(compile_kwargs={"literal_binds": True})
            )
            assert "rooms.tenant_id = 'tenant-abc'" in operator_readable_compiled

            operator_agent_compiled = str(
                visible_to_agent(operator, agent_id="agent-1").compile(
                    compile_kwargs={"literal_binds": True}
                )
            )
            assert "rooms.tenant_id = 'tenant-abc'" in operator_agent_compiled

            for principal in (reader, ownerless, operator):
                await store.list_readable(mock_session, principal)
                await store.page_readable(
                    mock_session,
                    principal,
                    include_archived=False,
                    search="general",
                    after=None,
                    limit=10,
                )
                await store.page_all(
                    mock_session,
                    include_archived=False,
                    name_contains="general",
                    limit=10,
                    after=None,
                    reader=principal,
                    member_agent_id="agent-1",
                )
                await store.list_visible_to_agent(
                    mock_session,
                    reader=principal,
                    member_agent_id="agent-1",
                    include_archived=False,
                )
            await store.visible_room_ids(
                mock_session, ["room-1"], readable_by(operator)
            )
            await store.visible_names(mock_session, ["room-1"], readable_by(operator))
            await store.involved_room_ids(mock_session, "user-1", ["room-1"])
            await store.person_room_ids(mock_session, "user-1", ["room-1"])
            await store.last_message_at(mock_session, ["room-1"])
            await store.admin_room_ids(mock_session, "user-1", ["room-1"])
            await store.rooms_of_agents(
                mock_session, ["agent-1"], readable_by(operator)
            )
            await store.get_all(mock_session)
            await store.get_all(mock_session, include_archived=True)

        assert mock_session.execute.call_count == 21
        for call in mock_session.execute.call_args_list:
            stmt = call[0][0]
            compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
            assert "rooms.tenant_id = 'tenant-abc'" in compiled
            assert "tenant-other" not in compiled

    async def test_public_rooms_in_another_tenant_are_not_returned(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = RoomStore()
        other_tenant = f"tenant-{uuid.uuid4().hex[:8]}"

        async with session_factory() as session:
            session.add(Tenant(id=other_tenant, slug=other_tenant, name=other_tenant))
            user = User(name="shared-user", email="shared@example.com", role="user")
            session.add(user)
            await session.flush()
            own_room = await _make_room(session, "!own-public:switch.local")
            own_private = Room(
                transport_room_id="!own-private:switch.local",
                name="own-private",
                description="Private room in own tenant",
                owner_id=user.id,
                read_visibility="private",
                write_visibility="private",
            )
            session.add(own_private)
            await session.flush()
            own_id, own_private_id, user_id = own_room.id, own_private.id, user.id
            await session.commit()

        async with tenant_session(session_factory, other_tenant) as other_session:
            other_room = await _make_room(other_session, "!other-public:switch.local")
            other_room.owner_id = user_id
            other_private = Room(
                transport_room_id="!other-private:switch.local",
                name="other-private",
                description="Private room in other tenant",
                owner_id=user_id,
                read_visibility="private",
                write_visibility="private",
            )
            other_session.add(other_private)
            await other_session.flush()
            other_id, other_private_id = other_room.id, other_private.id
            await other_session.commit()

        reader = Principal(user_id, is_admin=False, is_operator=False)
        operator = Principal(user_id, is_admin=True, is_operator=True)
        all_room_ids = [own_id, own_private_id, other_id, other_private_id]

        async with session_factory() as verify:
            assert {r.id for r in await store.list_readable(verify, reader)} == {
                own_id,
                own_private_id,
            }
            assert {r.id for r in await store.list_readable(verify, operator)} == {
                own_id,
                own_private_id,
            }
            assert {
                r.id
                for r in await store.page_readable(
                    verify,
                    reader,
                    include_archived=False,
                    search=None,
                    after=None,
                    limit=10,
                )
            } == {own_id, own_private_id}
            assert {
                r.id
                for r in await store.page_readable(
                    verify,
                    operator,
                    include_archived=False,
                    search=None,
                    after=None,
                    limit=10,
                )
            } == {own_id, own_private_id}
            assert {
                r.id
                for r in await store.list_visible_to_agent(
                    verify,
                    reader=reader,
                    member_agent_id="agent-none",
                    include_archived=False,
                )
            } == {own_id, own_private_id}
            assert {
                r.id
                for r in await store.list_visible_to_agent(
                    verify,
                    reader=operator,
                    member_agent_id="agent-none",
                    include_archived=False,
                )
            } == {own_id, own_private_id}
            assert await store.visible_room_ids(
                verify, all_room_ids, readable_by(operator)
            ) == {own_id, own_private_id}
            assert set(
                await store.visible_names(verify, all_room_ids, readable_by(operator))
            ) == {own_id, own_private_id}
            assert await store.involved_room_ids(verify, user_id, all_room_ids) == {
                own_private_id,
            }
            assert await store.person_room_ids(verify, user_id, all_room_ids) == {
                own_private_id,
            }
            assert {r.id for r in await store.get_all(verify)} == {
                own_id,
                own_private_id,
            }

        async with tenant_session(session_factory, other_tenant) as verify:
            assert {r.id for r in await store.list_readable(verify, reader)} == {
                other_id,
                other_private_id,
            }
            assert {r.id for r in await store.list_readable(verify, operator)} == {
                other_id,
                other_private_id,
            }
            assert {r.id for r in await store.get_all(verify)} == {
                other_id,
                other_private_id,
            }

    async def test_get_all_returns_only_bound_tenants_rooms_with_and_without_archived(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        store = RoomStore()
        other_tenant = f"tenant-{uuid.uuid4().hex[:8]}"

        async with session_factory() as session:
            session.add(Tenant(id=other_tenant, slug=other_tenant, name=other_tenant))
            own_active = await _make_room(session, "!own-active:switch.local")
            own_archived = await _make_room(session, "!own-archived:switch.local")
            await store.set_archived(session, own_archived.id, True)
            own_active_id, own_archived_id = own_active.id, own_archived.id
            await session.commit()

        async with tenant_session(session_factory, other_tenant) as other_session:
            other_active = await _make_room(other_session, "!other-active:switch.local")
            other_archived = await _make_room(
                other_session, "!other-archived:switch.local"
            )
            await store.set_archived(other_session, other_archived.id, True)
            other_active_id, other_archived_id = other_active.id, other_archived.id
            await other_session.commit()

        async with session_factory() as verify:
            assert {r.id for r in await store.get_all(verify)} == {own_active_id}
            assert {
                r.id for r in await store.get_all(verify, include_archived=True)
            } == {own_active_id, own_archived_id}

        async with tenant_session(session_factory, other_tenant) as verify:
            assert {r.id for r in await store.get_all(verify)} == {other_active_id}
            assert {
                r.id for r in await store.get_all(verify, include_archived=True)
            } == {other_active_id, other_archived_id}

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    Agent,
    AgentConnectionRecord,
    AgentConnectionRoom,
    AgentSessionPlacement,
    ApiKey,
    Client,
    Room,
    Tenant,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_connection_store import AgentConnectionStore
from switch_core.tenant_context import no_tenant

pytestmark = pytest.mark.no_ambient_tenant


async def _make_tenant_agent_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[Tenant, Tenant, Agent, Room]:
    suffix = uuid.uuid4().hex[:8]
    with no_tenant():
        async with session_factory() as session:
            tenant_a = Tenant(slug=f"tenant-a-{suffix}", name=f"Tenant A {suffix}")
            tenant_b = Tenant(slug=f"tenant-b-{suffix}", name=f"Tenant B {suffix}")
            session.add_all([tenant_a, tenant_b])
            await session.commit()

    async with tenant_session(session_factory, tenant_a.id) as session:
        user = User(
            name=f"user-{suffix}",
            email=f"user-{suffix}@example.test",
            role="user",
            password_hash="x",
        )
        session.add(user)
        await session.flush()
        api_key = ApiKey(
            user_id=user.id,
            key_hash=f"hash-{suffix}",
            encrypted_key="enc",
            label=f"key-{suffix}",
            type="agent",
        )
        client = Client(
            transport_user_id=f"@agent-{suffix}:test",
            display_name=f"agent-{suffix}",
            type="agent",
        )
        session.add_all([api_key, client])
        await session.flush()
        agent = Agent(
            name=f"agent-{suffix}",
            description="test agent",
            agent_type="always_on",
            connector_type="claude_code",
            integration_profile={"connection_model": "always_on"},
            client_id=client.id,
            api_key_id=api_key.id,
        )
        room = Room(
            transport_room_id=f"!room-{suffix}:test",
            name=f"room-{suffix}",
            description="test room",
        )
        session.add_all([agent, room])
        await session.commit()

    return tenant_a, tenant_b, agent, room


async def test_record_open_conflict_update_requires_matching_tenant_id(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant_a, tenant_b, agent, _room = await _make_tenant_agent_room(session_factory)
    store = AgentConnectionStore()
    conn_id = f"conn-{uuid.uuid4().hex[:8]}"

    with no_tenant():
        async with session_factory() as session:
            written = await store.record_open(
                session,
                tenant_id=tenant_a.id,
                connection_id=conn_id,
                agent_id=agent.id,
                process_id="proc-a",
                incarnation=1,
                scope="all",
                delivery_filter="addressed",
                spawn_capable=True,
                transport="websocket",
                speaks=10,
                accepts=10,
            )
            assert written is True
            await session.commit()

        async with session_factory() as session:
            written = await store.record_open(
                session,
                tenant_id=tenant_b.id,
                connection_id=conn_id,
                agent_id=agent.id,
                process_id="proc-b",
                incarnation=2,
                scope="all",
                delivery_filter="addressed",
                spawn_capable=True,
                transport="websocket",
                speaks=10,
                accepts=10,
            )
            assert written is False
            await session.commit()

        async with session_factory() as session:
            row = await session.get(AgentConnectionRecord, conn_id)
            assert row is not None
            assert row.tenant_id == tenant_a.id
            assert row.process_id == "proc-a"
            assert row.incarnation == 1


async def test_replace_slots_does_not_delete_another_tenants_slots(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    tenant_a, tenant_b, agent, room = await _make_tenant_agent_room(session_factory)
    store = AgentConnectionStore()
    conn_id = f"conn-{uuid.uuid4().hex[:8]}"

    with no_tenant():
        async with session_factory() as session:
            written = await store.record_open(
                session,
                tenant_id=tenant_a.id,
                connection_id=conn_id,
                agent_id=agent.id,
                process_id="proc-a",
                incarnation=1,
                scope="all",
                delivery_filter="addressed",
                spawn_capable=True,
                transport="websocket",
                speaks=10,
                accepts=10,
            )
            assert written is True
            await store.replace_slots(
                session,
                tenant_id=tenant_a.id,
                agent_id=agent.id,
                claims={room.id: conn_id},
                placements={"sess-1": (room.id, conn_id)},
            )
            await session.commit()

        async with session_factory() as session:
            await store.replace_slots(
                session,
                tenant_id=tenant_b.id,
                agent_id=agent.id,
                claims={},
                placements={},
            )
            await session.commit()

        async with session_factory() as session:
            claims = list(
                await session.scalars(
                    select(AgentConnectionRoom).where(
                        AgentConnectionRoom.agent_id == agent.id
                    )
                )
            )
            placements = list(
                await session.scalars(
                    select(AgentSessionPlacement).where(
                        AgentSessionPlacement.agent_id == agent.id
                    )
                )
            )
            assert [(c.tenant_id, c.room_id, c.connection_id) for c in claims] == [
                (tenant_a.id, room.id, conn_id)
            ]
            assert [
                (p.tenant_id, p.session_id, p.room_id, p.connection_id)
                for p in placements
            ] == [(tenant_a.id, "sess-1", room.id, conn_id)]

        async with session_factory() as session:
            await store.replace_slots(
                session,
                tenant_id=tenant_a.id,
                agent_id=agent.id,
                claims={},
                placements={},
            )
            await session.commit()

        async with session_factory() as session:
            claims = list(
                await session.scalars(
                    select(AgentConnectionRoom).where(
                        AgentConnectionRoom.agent_id == agent.id
                    )
                )
            )
            placements = list(
                await session.scalars(
                    select(AgentSessionPlacement).where(
                        AgentSessionPlacement.agent_id == agent.id
                    )
                )
            )
            assert claims == []
            assert placements == []

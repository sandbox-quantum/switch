"""Two-tenant behaviour for the multi-tenancy Phase 1 schema (CHOO-2623).

Every fixture in the rest of the suite runs against a single tenant (tenant
zero), so none of it can tell a composite foreign key from a single-column
one, or a per-tenant unique constraint from a global one — the two schemas
behave identically until a second tenant exists. These tests are the ones
that actually create one.
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    Agent,
    ApiKey,
    Client,
    CollaborationBridge,
    CustomConnector,
    Document,
    RoomGroup,
    Tenant,
    User,
)

TENANT_A = "tenant-a"
TENANT_B = "tenant-b"


async def _make_tenant(session: AsyncSession, tenant_id: str) -> Tenant:
    tenant = Tenant(id=tenant_id, slug=tenant_id, name=tenant_id)
    session.add(tenant)
    await session.flush()
    return tenant


async def _make_user(session: AsyncSession, name: str) -> User:
    user = User(name=name, email=f"{name}@example.invalid", role="user")
    session.add(user)
    await session.flush()
    return user


async def _make_client(
    session: AsyncSession, tenant_id: str, transport_user_id: str
) -> Client:
    client = Client(
        tenant_id=tenant_id,
        transport_user_id=transport_user_id,
        display_name=transport_user_id,
        type="agent",
    )
    session.add(client)
    await session.flush()
    return client


async def _make_api_key(
    session: AsyncSession, tenant_id: str, user_id: str, label: str
) -> ApiKey:
    api_key = ApiKey(
        tenant_id=tenant_id,
        user_id=user_id,
        key_hash=f"hash-{tenant_id}-{label}",
        encrypted_key="enc",
        label=label,
        type="agent",
    )
    session.add(api_key)
    await session.flush()
    return api_key


async def _make_agent(
    session: AsyncSession,
    tenant_id: str,
    name: str,
    owner_id: str,
    *,
    parent_agent_id: str | None = None,
) -> Agent:
    client = await _make_client(session, tenant_id, f"@{tenant_id}-{name}:test")
    api_key = await _make_api_key(session, tenant_id, owner_id, name)
    agent = Agent(
        tenant_id=tenant_id,
        name=name,
        description=f"{name} desc",
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={"connection_model": "always_on"},
        client_id=client.id,
        api_key_id=api_key.id,
        owner_id=owner_id,
        parent_agent_id=parent_agent_id,
    )
    session.add(agent)
    await session.flush()
    return agent


class TestCrossTenantForeignKeyRejected:
    async def test_child_row_disagreeing_with_parent_tenant_is_rejected(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """An agent in tenant B naming a client that actually belongs to
        tenant A must fail at the database, via `fk_agents_client` — the
        composite key is the thing that makes this unrepresentable, not
        application code that happens to always pass matching ids."""
        async with session_factory() as session:
            tenant_a = await _make_tenant(session, TENANT_A)
            tenant_b = await _make_tenant(session, TENANT_B)
            owner = await _make_user(session, "cross-tenant-owner")
            client_in_a = await _make_client(session, tenant_a.id, "@mismatch:test")
            api_key_in_b = await _make_api_key(
                session, tenant_b.id, owner.id, "mismatched"
            )
            await session.commit()

            mismatched_agent = Agent(
                tenant_id=tenant_b.id,
                name="mismatched",
                description="disagrees with its own client's tenant",
                agent_type="always_on",
                connector_type="claude_code",
                integration_profile={"connection_model": "always_on"},
                client_id=client_in_a.id,
                api_key_id=api_key_in_b.id,
                owner_id=owner.id,
            )
            session.add(mismatched_agent)
            with pytest.raises(IntegrityError):
                await session.flush()


class TestPerTenantUniqueness:
    async def test_second_default_bridge_in_same_tenant_still_rejected(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """The partial unique index is per-tenant now, not gone: two defaults
        in the *same* tenant must still collide."""
        async with session_factory() as session:
            tenant_a = await _make_tenant(session, TENANT_A)
            client_1 = await _make_client(session, tenant_a.id, "@bridge-1:test")
            client_2 = await _make_client(session, tenant_a.id, "@bridge-2:test")

            first = CollaborationBridge(
                tenant_id=tenant_a.id,
                type="slack",
                display_name="First",
                client_id=client_1.id,
                status="active",
                is_default=True,
            )
            session.add(first)
            await session.commit()

            second = CollaborationBridge(
                tenant_id=tenant_a.id,
                type="slack",
                display_name="Second",
                client_id=client_2.id,
                status="active",
                is_default=True,
            )
            session.add(second)
            with pytest.raises(IntegrityError):
                await session.flush()

    async def test_custom_connector_slug_is_unique_per_tenant_not_globally(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            tenant_a = await _make_tenant(session, TENANT_A)
            tenant_b = await _make_tenant(session, TENANT_B)
            owner = await _make_user(session, "connector-owner")

            in_a = CustomConnector(
                tenant_id=tenant_a.id,
                slug="custom-deadbeef",
                owner_id=owner.id,
                audience="workspace",
                url="https://mcp-a.example.com/mcp",
                name="Connector A",
                description="In tenant A",
                auth_type="none",
            )
            in_b = CustomConnector(
                tenant_id=tenant_b.id,
                slug="custom-deadbeef",
                owner_id=owner.id,
                audience="workspace",
                url="https://mcp-b.example.com/mcp",
                name="Connector B",
                description="In tenant B",
                auth_type="none",
            )
            session.add_all([in_a, in_b])
            await session.commit()
            session.expunge_all()

            duplicate_in_a = CustomConnector(
                tenant_id=tenant_a.id,
                slug="custom-deadbeef",
                owner_id=owner.id,
                audience="personal",
                url="https://mcp-a2.example.com/mcp",
                name="Duplicate A",
                description="Duplicate in tenant A",
                auth_type="none",
            )
            session.add(duplicate_in_a)
            with pytest.raises(IntegrityError):
                await session.flush()


class TestSetNullOnDeleteKeepsTenantIdIntact:
    """`ON DELETE SET NULL (<col>)` names its column so the delete only nulls
    that column, never `tenant_id` — a plain multi-column `SET NULL` would
    null both and then fail the `NOT NULL` constraint on `tenant_id`, which
    is exactly the bug this form exists to avoid (see the design doc's
    "Composite foreign keys" section). These three keys have no other test
    exercising the database's own `ON DELETE` behaviour directly: existing
    coverage either goes through store methods that reparent explicitly
    before deleting (room groups) or covers a different key (`rooms.group_id`,
    `messages.sender_client_id`)."""

    async def test_deleting_parent_agent_nulls_only_parent_agent_id(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            tenant = await _make_tenant(session, TENANT_A)
            tenant_id = tenant.id
            owner = await _make_user(session, "set-null-agent-owner")
            parent = await _make_agent(session, tenant_id, "parent-agent", owner.id)
            child = await _make_agent(
                session,
                tenant_id,
                "child-agent",
                owner.id,
                parent_agent_id=parent.id,
            )
            await session.commit()
            child_id = child.id

            await session.execute(delete(Agent).where(Agent.id == parent.id))
            await session.commit()
            session.expire_all()

            refreshed = await session.get(Agent, child_id)
            assert refreshed is not None
            assert refreshed.parent_agent_id is None
            assert refreshed.tenant_id == tenant_id

    async def test_deleting_creator_agent_nulls_only_created_by_agent_id(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            tenant = await _make_tenant(session, TENANT_A)
            tenant_id = tenant.id
            owner = await _make_user(session, "set-null-doc-owner")
            creator = await _make_agent(session, tenant_id, "creator-agent", owner.id)
            document = Document(
                tenant_id=tenant_id,
                owner_id=owner.id,
                room_id=None,
                created_by_agent_id=creator.id,
                read_visibility="private",
                write_visibility="private",
                name="doc",
                description="doc desc",
                instructions="doc instructions",
                content="doc content",
            )
            session.add(document)
            await session.commit()
            document_id = document.id

            await session.execute(delete(Agent).where(Agent.id == creator.id))
            await session.commit()
            session.expire_all()

            refreshed = await session.get(Document, document_id)
            assert refreshed is not None
            assert refreshed.created_by_agent_id is None
            assert refreshed.tenant_id == tenant_id

    async def test_deleting_parent_group_nulls_only_parent_group_id(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Deletes the parent group directly (unlike `RoomGroupStore.delete`,
        which reparents children first) so the FK's own `SET NULL` is what is
        under test, not the store's promote-on-delete behaviour."""
        async with session_factory() as session:
            tenant = await _make_tenant(session, TENANT_A)
            tenant_id = tenant.id
            parent = RoomGroup(tenant_id=tenant_id, name="parent-group")
            session.add(parent)
            await session.flush()
            child = RoomGroup(
                tenant_id=tenant_id, name="child-group", parent_group_id=parent.id
            )
            session.add(child)
            await session.commit()
            child_id = child.id

            await session.execute(delete(RoomGroup).where(RoomGroup.id == parent.id))
            await session.commit()
            session.expire_all()

            refreshed = await session.get(RoomGroup, child_id)
            assert refreshed is not None
            assert refreshed.parent_group_id is None
            assert refreshed.tenant_id == tenant_id

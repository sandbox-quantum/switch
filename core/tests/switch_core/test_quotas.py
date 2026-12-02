"""What one person and one workspace may create, counted in real Postgres."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    CONTROLLER_ENROLLMENT_KEY_TYPE,
    TENANT_ZERO_ID,
    Agent,
    AgentController,
    AgentControllerEnrollmentCode,
    ApiKey,
    Client,
    Room,
    User,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.gateway.agents import register_known_subagents
from switch_core.gateway.schemas import BulkSubagentSpec, RegisterKnownSubagentsRequest
from switch_core.quotas import (
    UNLIMITED,
    QuotaExceeded,
    require_agent_room,
    require_api_key_room,
    require_controller_room,
    require_enrollment_code_room,
    require_room_room,
    require_unarchive_room,
)
from switch_core.room_service import RoomService

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


async def _user(session: AsyncSession, *, role: str = "user") -> User:
    name = f"u-{uuid.uuid4().hex[:8]}"
    user = User(name=name, email=f"{name}@example.invalid", role=role)
    session.add(user)
    await session.flush()
    return user


async def _key(session: AsyncSession, user: User, key_type: str) -> ApiKey:
    key = ApiKey(
        user_id=user.id,
        key_hash=f"hash-{uuid.uuid4()}",
        encrypted_key="enc",
        label="key",
        type=key_type,
    )
    session.add(key)
    await session.flush()
    return key


async def _agent(
    session: AsyncSession, owner: User, parent: Agent | None = None
) -> Agent:
    name = f"agent-{uuid.uuid4().hex[:8]}"
    key = await _key(session, owner, "agent")
    client = Client(transport_user_id=f"@{name}:test", display_name=name, type="agent")
    session.add(client)
    await session.flush()
    agent = Agent(
        name=name,
        description=name,
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={"connection_model": "always_on"},
        client_id=client.id,
        api_key_id=key.id,
        owner_id=owner.id,
        parent_agent_id=None if parent is None else parent.id,
    )
    session.add(agent)
    await session.flush()
    return agent


async def _room(
    session: AsyncSession,
    created_by: str | None,
    created_at: datetime,
    *,
    archived: bool = False,
) -> Room:
    name = f"room-{uuid.uuid4().hex[:8]}"
    room = Room(
        transport_room_id=f"!{name}:test",
        name=name,
        description=name,
        created_by=created_by,
        created_at=created_at,
        archived_at=created_at if archived else None,
    )
    session.add(room)
    await session.flush()
    return room


def _room_service(
    session_factory: async_sessionmaker[AsyncSession], *, rooms_per_workspace: int
) -> RoomService:
    """Only what archiving reads before it writes: a refusal comes first."""
    rooms = object.__new__(RoomService)
    rooms._session_factory = session_factory
    rooms._room_store = RoomStore()
    rooms.use_quotas(replace(UNLIMITED, rooms_per_workspace=rooms_per_workspace))
    return rooms


async def _code(
    session: AsyncSession,
    owner: User,
    *,
    expires_at: datetime,
    used_at: datetime | None = None,
) -> None:
    key = await _key(session, owner, CONTROLLER_ENROLLMENT_KEY_TYPE)
    session.add(
        AgentControllerEnrollmentCode(
            owner_id=owner.id,
            api_key_id=key.id,
            expires_at=expires_at,
            used_at=used_at,
        )
    )
    await session.flush()


class TestAgents:
    async def test_a_person_at_their_quota_is_refused_naming_the_setting(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, agents_per_user=2)
        async with session_factory() as session:
            owner = await _user(session)
            other = await _user(session)
            await _agent(session, owner)
            await require_agent_room(session, quotas, owner.id, None)
            await _agent(session, owner)

            with pytest.raises(QuotaExceeded, match="QUOTA_AGENTS_PER_USER=2"):
                await require_agent_room(session, quotas, owner.id, None)
            await require_agent_room(session, quotas, other.id, None)

    async def test_a_workspace_at_its_quota_refuses_everyone(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, agents_per_workspace=2)
        async with session_factory() as session:
            first = await _user(session)
            second = await _user(session)
            third = await _user(session)
            await _agent(session, first)
            await _agent(session, second)

            with pytest.raises(QuotaExceeded, match="QUOTA_AGENTS_PER_WORKSPACE=2"):
                await require_agent_room(session, quotas, third.id, None)

    async def test_an_operator_is_exempt(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, agents_per_user=1, agents_per_workspace=1)
        async with session_factory() as session:
            operator = await _user(session, role="admin")
            await _agent(session, operator)
            await _agent(session, operator)

            await require_agent_room(session, quotas, operator.id, None)

    async def test_a_person_over_a_lowered_quota_keeps_what_they_have(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _user(session)
            for _ in range(3):
                await _agent(session, owner)

            with pytest.raises(QuotaExceeded, match="already have 3 agents"):
                await require_agent_room(
                    session, replace(UNLIMITED, agents_per_user=1), owner.id, None
                )
            kept = await session.scalar(
                select(func.count())
                .select_from(Agent)
                .where(Agent.owner_id == owner.id)
            )
        assert kept == 3


class TestSubagents:
    async def test_subagents_count_against_their_parent_not_owner_or_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(
            UNLIMITED, agents_per_user=2, agents_per_workspace=2, subagents_per_agent=3
        )
        async with session_factory() as session:
            owner = await _user(session)
            parent = await _agent(session, owner)
            for _ in range(3):
                await _agent(session, owner, parent)

            await require_agent_room(session, quotas, owner.id, None)
            with pytest.raises(QuotaExceeded, match="QUOTA_SUBAGENTS_PER_AGENT=3"):
                await require_agent_room(session, quotas, owner.id, parent.id)
            sibling = await _agent(session, owner)
            await require_agent_room(session, quotas, owner.id, sibling.id)

    async def test_a_line_of_subagents_counts_against_the_agent_at_its_top(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Each agent in the line has one child, and the line is still held
        to the quota of the agent it starts from."""
        quotas = replace(UNLIMITED, subagents_per_agent=3)
        async with session_factory() as session:
            owner = await _user(session)
            top = await _agent(session, owner)
            last = top
            for _ in range(3):
                last = await _agent(session, owner, last)

            with pytest.raises(QuotaExceeded, match="QUOTA_SUBAGENTS_PER_AGENT=3"):
                await require_agent_room(session, quotas, owner.id, last.id)
            with pytest.raises(QuotaExceeded, match="QUOTA_SUBAGENTS_PER_AGENT=3"):
                await require_agent_room(session, quotas, owner.id, top.id)

    async def test_registering_no_new_subagent_is_never_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """A parent over the quota from before it existed registers its
        subagents again."""
        quotas = replace(UNLIMITED, subagents_per_agent=1)
        async with session_factory() as session:
            owner = await _user(session)
            parent = await _agent(session, owner)
            for _ in range(3):
                await _agent(session, owner, parent)

            await require_agent_room(session, quotas, owner.id, parent.id, 0)

    async def test_a_batch_past_the_quota_is_refused_whole(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, subagents_per_agent=5)
        async with session_factory() as session:
            owner = await _user(session)
            parent = await _agent(session, owner)
            await _agent(session, owner, parent)

            await require_agent_room(session, quotas, owner.id, parent.id, 4)
            with pytest.raises(QuotaExceeded, match="5 more would pass"):
                await require_agent_room(session, quotas, owner.id, parent.id, 5)

    async def test_the_bulk_route_registers_none_of_a_batch_past_the_quota(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _user(session)
            parent = await _agent(session, owner)
            await session.commit()
            register = AsyncMock()
            protocol = SimpleNamespace(
                quotas=replace(UNLIMITED, subagents_per_agent=2),
                register_agent=register,
            )
            request = RegisterKnownSubagentsRequest(
                agent_type="claude-code",
                parent_agent_id=parent.id,
                subagents=[
                    BulkSubagentSpec(subagent_name=name, description=name)
                    for name in ("a", "b", "c")
                ],
            )

            with pytest.raises(HTTPException) as refused:
                await register_known_subagents(
                    req=request,
                    user=owner,
                    protocol=protocol,  # type: ignore[arg-type]
                    session=session,
                    agent_store=AgentStore(),
                    is_admin=False,
                )
        assert refused.value.status_code == 400
        assert "QUOTA_SUBAGENTS_PER_AGENT=2" in str(refused.value.detail)
        register.assert_not_awaited()


class TestRooms:
    async def test_a_workspace_at_its_quota_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, rooms_per_workspace=2)
        async with session_factory() as session:
            await _room(session, None, NOW - timedelta(days=10))
            await _room(session, None, NOW - timedelta(days=10))
            person = await _user(session)

            with pytest.raises(QuotaExceeded, match="QUOTA_ROOMS_PER_WORKSPACE=2"):
                await require_room_room(session, quotas, person.id, NOW)
            with pytest.raises(QuotaExceeded, match="QUOTA_ROOMS_PER_WORKSPACE=2"):
                await require_room_room(session, quotas, None, NOW)

    async def test_archived_rooms_are_not_counted(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Archiving a room is how a workspace at its quota makes room."""
        quotas = replace(UNLIMITED, rooms_per_workspace=2)
        async with session_factory() as session:
            await _room(session, None, NOW - timedelta(days=10))
            await _room(session, None, NOW - timedelta(days=10))
            person = await _user(session)
            with pytest.raises(QuotaExceeded):
                await require_room_room(session, quotas, person.id, NOW)

            await session.execute(
                update(Room)
                .where(
                    Room.id
                    == select(Room.id).order_by(Room.id).limit(1).scalar_subquery()
                )
                .values(archived_at=NOW)
            )
            await require_room_room(session, quotas, person.id, NOW)

    async def test_a_person_is_held_to_an_hourly_rate_and_it_lifts(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, rooms_per_user_per_hour=2)
        async with session_factory() as session:
            person = await _user(session)
            other = await _user(session)
            await _room(session, person.id, NOW - timedelta(minutes=50))
            await _room(session, person.id, NOW - timedelta(minutes=5))

            with pytest.raises(QuotaExceeded, match="QUOTA_ROOMS_PER_USER_PER_HOUR=2"):
                await require_room_room(session, quotas, person.id, NOW)
            await require_room_room(session, quotas, other.id, NOW)
            await require_room_room(
                session, quotas, person.id, NOW + timedelta(minutes=11)
            )

    async def test_an_operator_is_exempt(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, rooms_per_workspace=1, rooms_per_user_per_hour=1)
        async with session_factory() as session:
            operator = await _user(session, role="admin")
            await _room(session, operator.id, NOW - timedelta(minutes=1))

            await require_room_room(session, quotas, operator.id, NOW)


class TestUnarchive:
    async def test_only_rooms_not_archived_count_and_an_operator_is_exempt(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, rooms_per_workspace=2)
        async with session_factory() as session:
            person = await _user(session)
            operator = await _user(session, role="admin")
            await _room(session, None, NOW, archived=True)
            await _room(session, None, NOW)

            await require_unarchive_room(session, quotas, person.id, 1)
            with pytest.raises(QuotaExceeded, match="QUOTA_ROOMS_PER_WORKSPACE=2"):
                await require_unarchive_room(session, quotas, person.id, 2)
            await require_unarchive_room(session, quotas, operator.id, 2)
            await require_unarchive_room(session, quotas, person.id, 0)

    async def test_a_room_is_not_brought_back_past_the_quota(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            person = await _user(session)
            archived = await _room(session, None, NOW, archived=True)
            await _room(session, None, NOW)
            await session.commit()
        rooms = _room_service(session_factory, rooms_per_workspace=1)

        with pytest.raises(QuotaExceeded, match="QUOTA_ROOMS_PER_WORKSPACE=1"):
            await rooms.set_room_archived(archived.id, False, acting_user_id=person.id)
        async with session_factory() as session:
            room = await session.get(Room, archived.id)
        assert room is not None and room.archived_at is not None

    async def test_a_batch_past_the_quota_is_refused_whole(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            person = await _user(session)
            batch = [
                (await _room(session, None, NOW, archived=True)).id for _ in range(3)
            ]
            await _room(session, None, NOW)
            await session.commit()
        rooms = _room_service(session_factory, rooms_per_workspace=3)

        with pytest.raises(QuotaExceeded, match="Nothing was unarchived"):
            await rooms.set_rooms_archived(
                TENANT_ZERO_ID, batch, False, acting_user_id=person.id
            )
        async with session_factory() as session:
            still = await session.scalar(
                select(func.count())
                .select_from(Room)
                .where(Room.id.in_(batch), Room.archived_at.is_not(None))
            )
        assert still == 3


class TestApiKeys:
    async def test_a_person_at_their_quota_is_refused_counting_only_that_type(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, api_keys_per_user=2)
        async with session_factory() as session:
            person = await _user(session)
            operator = await _user(session, role="admin")
            await _key(session, person, "registration")
            await _key(session, person, "agent")
            await require_api_key_room(session, quotas, person.id, "registration")
            await _key(session, person, "registration")
            for _ in range(2):
                await _key(session, operator, "registration")

            with pytest.raises(QuotaExceeded, match="QUOTA_API_KEYS_PER_USER=2"):
                await require_api_key_room(session, quotas, person.id, "registration")
            await require_api_key_room(session, quotas, operator.id, "registration")


class TestControllers:
    async def test_revoked_controllers_are_not_counted(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, controllers_per_user=1)
        async with session_factory() as session:
            person = await _user(session)
            operator = await _user(session, role="admin")
            session.add(
                AgentController(
                    owner_id=person.id, name="old", kind="console", revoked_at=NOW
                )
            )
            await session.flush()
            await require_controller_room(session, quotas, person.id)
            session.add(AgentController(owner_id=person.id, name="m", kind="console"))
            session.add(AgentController(owner_id=operator.id, name="m", kind="console"))
            await session.flush()

            with pytest.raises(QuotaExceeded, match="QUOTA_CONTROLLERS_PER_USER=1"):
                await require_controller_room(session, quotas, person.id)
            await require_controller_room(session, quotas, operator.id)


class TestEnrollmentCodes:
    async def test_only_codes_still_usable_are_counted(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, enrollment_codes_per_user=1)
        async with session_factory() as session:
            person = await _user(session)
            await _code(session, person, expires_at=NOW - timedelta(minutes=1))
            await _code(
                session,
                person,
                expires_at=NOW + timedelta(minutes=5),
                used_at=NOW - timedelta(minutes=1),
            )
            await require_enrollment_code_room(session, quotas, person.id, NOW)
            await _code(session, person, expires_at=NOW + timedelta(minutes=5))

            with pytest.raises(
                QuotaExceeded, match="QUOTA_ENROLLMENT_CODES_PER_USER=1"
            ):
                await require_enrollment_code_room(session, quotas, person.id, NOW)

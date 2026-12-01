"""What one person and one workspace may create, counted in real Postgres."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    CONTROLLER_ENROLLMENT_KEY_TYPE,
    Agent,
    AgentController,
    AgentControllerEnrollmentCode,
    ApiKey,
    Client,
    Room,
    User,
)
from switch_core.quotas import (
    UNLIMITED,
    QuotaExceeded,
    require_agent_room,
    require_api_key_room,
    require_controller_room,
    require_enrollment_code_room,
    require_room_room,
)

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


async def _agent(session: AsyncSession, owner: User) -> None:
    name = f"agent-{uuid.uuid4().hex[:8]}"
    key = await _key(session, owner, "agent")
    client = Client(transport_user_id=f"@{name}:test", display_name=name, type="agent")
    session.add(client)
    await session.flush()
    session.add(
        Agent(
            name=name,
            description=name,
            agent_type="always_on",
            connector_type="claude_code",
            integration_profile={"connection_model": "always_on"},
            client_id=client.id,
            api_key_id=key.id,
            owner_id=owner.id,
        )
    )
    await session.flush()


async def _room(
    session: AsyncSession, created_by: str | None, created_at: datetime
) -> None:
    name = f"room-{uuid.uuid4().hex[:8]}"
    session.add(
        Room(
            transport_room_id=f"!{name}:test",
            name=name,
            description=name,
            created_by=created_by,
            created_at=created_at,
        )
    )
    await session.flush()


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
            await require_agent_room(session, quotas, owner.id)
            await _agent(session, owner)

            with pytest.raises(QuotaExceeded, match="QUOTA_AGENTS_PER_USER=2"):
                await require_agent_room(session, quotas, owner.id)
            await require_agent_room(session, quotas, other.id)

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
                await require_agent_room(session, quotas, third.id)

    async def test_an_operator_is_exempt(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        quotas = replace(UNLIMITED, agents_per_user=1, agents_per_workspace=1)
        async with session_factory() as session:
            operator = await _user(session, role="admin")
            await _agent(session, operator)
            await _agent(session, operator)

            await require_agent_room(session, quotas, operator.id)

    async def test_a_person_over_a_lowered_quota_keeps_what_they_have(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = await _user(session)
            for _ in range(3):
                await _agent(session, owner)

            with pytest.raises(QuotaExceeded, match="already have 3 agents"):
                await require_agent_room(
                    session, replace(UNLIMITED, agents_per_user=1), owner.id
                )
            kept = await session.scalar(
                select(func.count())
                .select_from(Agent)
                .where(Agent.owner_id == owner.id)
            )
        assert kept == 3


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

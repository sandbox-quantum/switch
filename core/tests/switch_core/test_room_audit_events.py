"""Room and agent changes recorded in the audit log, in the transaction of the
change: memberships, archiving, and an agent registering."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import AuditAction
from switch_core.db.models import Agent, AuditEvent, Client, Room
from switch_core.db.stores.room_store import ROOM_CREATION_WINDOW_SECONDS, RoomStore
from switch_core.logging_context import log_context, structured_fields
from switch_core.room_service import RoomService
from switch_core.security_events import LOGGER_NAME
from tests.switch_core.bridges.agent.protocol.test_room_roster_authz import (
    _PROFILE,
    _make_public_room,
    _make_user,
    _register,
    _service,
)


async def _events(
    session_factory: async_sessionmaker[AsyncSession], action: AuditAction
) -> list[AuditEvent]:
    async with session_factory() as session:
        return list(
            (
                await session.execute(
                    select(AuditEvent)
                    .where(AuditEvent.action == action.value)
                    .order_by(AuditEvent.occurred_at)
                )
            )
            .scalars()
            .all()
        )


async def _client(
    session_factory: async_sessionmaker[AsyncSession],
    client_type: str,
    *,
    user_id: str | None,
) -> str:
    async with session_factory() as session:
        client = Client(
            transport_user_id=f"@{client_type}-client:test",
            display_name=f"{client_type} client",
            type=client_type,
            user_id=user_id,
        )
        session.add(client)
        await session.commit()
        return client.id


class TestMembership:
    async def test_an_agent_joining_and_leaving_is_recorded_once_each(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _make_user(session_factory, "owner")
        agent_id = await _register(_service(session_factory), "joiner", owner)
        room_id = await _make_public_room(
            session_factory, owner_id=owner, member_agent_ids=[]
        )
        async with session_factory() as session:
            client_id = await _agent_id_client(session, agent_id)
            with log_context(user_id=owner):
                assert await RoomStore().add_client(session, client_id, room_id)
                assert not await RoomStore().add_client(session, client_id, room_id)
            await session.commit()
        async with session_factory() as session:
            assert await RoomStore().remove_client(session, client_id, room_id)
            await session.commit()

        [added] = await _events(session_factory, AuditAction.ROOM_MEMBER_ADDED)
        assert added.target_type == "room"
        assert added.target_id == room_id
        assert added.actor_user_id == owner
        assert added.details == {
            "client_type": "agent",
            "client_id": client_id,
            "agent_id": agent_id,
            "agent_name": "joiner",
            "room_just_created": False,
        }
        [removed] = await _events(session_factory, AuditAction.ROOM_MEMBER_REMOVED)
        assert removed.actor_user_id is None
        assert removed.details is not None
        assert removed.details["agent_id"] == agent_id
        assert "room_just_created" not in removed.details

    async def test_a_person_in_console_is_recorded_and_a_bridge_is_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        person = await _make_user(session_factory, "person")
        member = await _client(session_factory, "member", user_id=person)
        bridge = await _client(session_factory, "bridge", user_id=None)
        room_id = await _make_public_room(
            session_factory, owner_id=person, member_agent_ids=[]
        )
        async with session_factory() as session:
            await RoomStore().add_client(session, member, room_id)
            await RoomStore().add_client(session, bridge, room_id)
            await session.commit()

        [added] = await _events(session_factory, AuditAction.ROOM_MEMBER_ADDED)
        assert added.details == {
            "client_type": "member",
            "client_id": member,
            "user_id": person,
            "room_just_created": True,
        }

    async def test_a_membership_that_rolls_back_leaves_no_event(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        person = await _make_user(session_factory, "person")
        member = await _client(session_factory, "member", user_id=person)
        room_id = await _make_public_room(
            session_factory, owner_id=person, member_agent_ids=[]
        )
        async with session_factory() as session:
            await RoomStore().add_client(session, member, room_id)
            await session.rollback()

        assert await _events(session_factory, AuditAction.ROOM_MEMBER_ADDED) == []


async def _room_made_by(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    created_by: str | None,
    created_by_agent_id: str | None = None,
    seconds_ago: float = 0,
) -> str:
    """A room whose row says who made it, and how long ago by the database's
    clock."""
    async with session_factory() as session:
        room = Room(
            transport_room_id="!made:test",
            name="made",
            description="",
            created_by=created_by,
            created_by_agent_id=created_by_agent_id,
            owner_id=created_by,
        )
        session.add(room)
        await session.flush()
        if seconds_ago:
            await session.execute(
                update(Room)
                .where(Room.id == room.id)
                .values(created_at=func.now() - timedelta(seconds=seconds_ago))
            )
        await session.commit()
        return room.id


async def _added_as(
    session_factory: async_sessionmaker[AsyncSession],
    room_id: str,
    *,
    user_id: str | None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Add a new person to the room as the request of `user_id` (and of
    `agent_id`, when an agent is calling), and return the event's details."""
    newcomer = await _make_user(session_factory, "newcomer")
    member = await _client(session_factory, "member", user_id=newcomer)
    async with session_factory() as session:
        with log_context(user_id=user_id, agent_id=agent_id):
            assert await RoomStore().add_client(session, member, room_id)
        await session.commit()
    [added] = await _events(session_factory, AuditAction.ROOM_MEMBER_ADDED)
    assert added.details is not None
    return added.details


class TestAddedWhileTheRoomIsMade:
    """`room_just_created` on an addition: true only when whoever made the
    room adds to it within `ROOM_CREATION_WINDOW_SECONDS` of making it."""

    async def test_the_person_who_just_made_the_room_filling_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        maker = await _make_user(session_factory, "maker")
        room_id = await _room_made_by(session_factory, created_by=maker)

        details = await _added_as(session_factory, room_id, user_id=maker)

        assert details["room_just_created"] is True

    async def test_the_same_person_adding_ten_minutes_later_is_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        maker = await _make_user(session_factory, "maker")
        room_id = await _room_made_by(
            session_factory, created_by=maker, seconds_ago=600
        )

        details = await _added_as(session_factory, room_id, user_id=maker)

        assert details["room_just_created"] is False

    async def test_an_addition_just_past_the_window_is_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        maker = await _make_user(session_factory, "maker")
        room_id = await _room_made_by(
            session_factory,
            created_by=maker,
            seconds_ago=ROOM_CREATION_WINDOW_SECONDS + 5,
        )

        details = await _added_as(session_factory, room_id, user_id=maker)

        assert details["room_just_created"] is False

    async def test_someone_else_adding_to_a_room_just_made_is_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        maker = await _make_user(session_factory, "maker")
        other = await _make_user(session_factory, "other")
        room_id = await _room_made_by(session_factory, created_by=maker)

        details = await _added_as(session_factory, room_id, user_id=other)

        assert details["room_just_created"] is False

    async def test_the_agent_that_just_made_the_room_filling_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _make_user(session_factory, "owner")
        lead = await _register(_service(session_factory), "lead", owner)
        room_id = await _room_made_by(
            session_factory, created_by=owner, created_by_agent_id=lead
        )

        details = await _added_as(
            session_factory, room_id, user_id=owner, agent_id=lead
        )

        assert details["room_just_created"] is True
        assert details["acting_agent_id"] == lead

    async def test_an_agent_calling_with_its_own_key_binds_no_person(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _make_user(session_factory, "owner")
        lead = await _register(_service(session_factory), "lead", owner)
        room_id = await _room_made_by(
            session_factory, created_by=owner, created_by_agent_id=lead
        )

        details = await _added_as(session_factory, room_id, user_id=None, agent_id=lead)

        assert details["room_just_created"] is True

    async def test_a_person_adding_to_a_room_their_agent_just_made_is_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _make_user(session_factory, "owner")
        lead = await _register(_service(session_factory), "lead", owner)
        room_id = await _room_made_by(
            session_factory, created_by=owner, created_by_agent_id=lead
        )

        details = await _added_as(session_factory, room_id, user_id=owner)

        assert details["room_just_created"] is False

    async def test_another_agent_of_the_same_owner_is_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _make_user(session_factory, "owner")
        svc = _service(session_factory)
        lead = await _register(svc, "lead", owner)
        other = await _register(svc, "other-agent", owner)
        room_id = await _room_made_by(
            session_factory, created_by=owner, created_by_agent_id=lead
        )

        details = await _added_as(
            session_factory, room_id, user_id=owner, agent_id=other
        )

        assert details["room_just_created"] is False

    async def test_an_agent_adding_to_a_room_its_owner_just_made_is_not(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _make_user(session_factory, "owner")
        agent = await _register(_service(session_factory), "helper", owner)
        room_id = await _room_made_by(session_factory, created_by=owner)

        details = await _added_as(
            session_factory, room_id, user_id=owner, agent_id=agent
        )

        assert details["room_just_created"] is False

    async def test_the_log_line_carries_it(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=LOGGER_NAME)
        maker = await _make_user(session_factory, "maker")
        room_id = await _room_made_by(session_factory, created_by=maker)

        await _added_as(session_factory, room_id, user_id=maker)

        [line] = [
            fields
            for record in caplog.records
            if record.name == LOGGER_NAME
            and (fields := structured_fields(record))["switch"]["action"]
            == AuditAction.ROOM_MEMBER_ADDED.value
        ]
        assert line["switch"]["actor_user_id"] == maker
        assert line["switch"]["room_id"] == room_id
        assert line["security_details"]["room_just_created"] is True


class _Listeners:
    def invalidate(self, *_: Any) -> None:
        return None

    def invalidate_agent(self, *_: Any) -> None:
        return None


def _room_service(session_factory: async_sessionmaker[AsyncSession]) -> RoomService:
    unused: Any = object()
    return RoomService(
        provisioning=unused,
        room_store=RoomStore(),
        agent_store=unused,
        client_lifecycle=unused,
        collab_lifecycle=unused,
        collab_bridge_store=unused,
        resource_service=unused,
        session_factory=session_factory,
        room_cache=_Listeners(),  # type: ignore[arg-type]
    )


class TestArchive:
    async def test_archiving_and_unarchiving_are_recorded_for_the_caller(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _make_user(session_factory, "owner")
        room_id = await _make_public_room(
            session_factory, owner_id=owner, member_agent_ids=[]
        )
        service = _room_service(session_factory)

        with log_context(user_id=owner):
            await service.set_room_archived(room_id, True, acting_user_id=None)
            await service.set_room_archived(room_id, True, acting_user_id=None)
            await service.set_room_archived(room_id, False, acting_user_id=None)

        [archived] = await _events(session_factory, AuditAction.ROOM_ARCHIVED)
        assert archived.target_id == room_id
        assert archived.actor_user_id == owner
        assert archived.details == {"name": "secret", "acting_agent_id": None}
        [unarchived] = await _events(session_factory, AuditAction.ROOM_UNARCHIVED)
        assert unarchived.target_id == room_id


class _Provisioning:
    async def delete_room(self, transport_room_id: str) -> None:
        return None


class TestDelete:
    async def test_deleting_a_room_is_recorded_with_the_deletion(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _make_user(session_factory, "owner")
        room_id = await _make_public_room(
            session_factory, owner_id=owner, member_agent_ids=[]
        )
        service = _room_service(session_factory)
        service._provisioning = _Provisioning()  # type: ignore[assignment]

        with log_context(user_id=owner):
            await service.delete_room(room_id, retire_channel=False)

        [deleted] = await _events(session_factory, AuditAction.ROOM_DELETED)
        assert deleted.target_id == room_id
        assert deleted.actor_user_id == owner
        assert deleted.details == {
            "name": "secret",
            "bridge_id": None,
            "acting_agent_id": None,
        }


class TestRegistration:
    async def test_a_new_agent_and_a_reregistration_are_recorded(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        owner = await _make_user(session_factory, "owner")
        svc = _service(session_factory)
        svc.api_key_cache = _Listeners()  # type: ignore[assignment]
        agent_id = await _register(svc, "newcomer", owner)
        await svc.register_agent(
            name="newcomer",
            description="again",
            connector_type="test",
            integration_profile=_PROFILE,
            owner_id=owner,
            overwrite=True,
            registration_path="token",
        )

        [registered] = await _events(session_factory, AuditAction.AGENT_REGISTERED)
        assert registered.target_type == "agent"
        assert registered.target_id == agent_id
        assert registered.actor_user_id == owner
        assert registered.details is not None
        assert registered.details["agent_name"] == "newcomer"
        assert registered.details["registration_path"] == "other"
        [again] = await _events(session_factory, AuditAction.AGENT_REREGISTERED)
        assert again.target_id == agent_id
        assert again.details is not None
        assert again.details["registration_path"] == "token"


async def _agent_id_client(session: AsyncSession, agent_id: str) -> str:
    agent = await session.get(Agent, agent_id)
    assert agent is not None
    return agent.client_id

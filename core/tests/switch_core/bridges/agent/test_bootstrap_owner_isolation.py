"""Agents added with the old shared registration token are all owned on
record by the bootstrap account, but none of them acts for it: to every
same-owner rule they are agents nobody owns. One cannot see another's rooms,
join them by inviting itself, change or remove another, or address another
through the owner's-agents rule, or act for the shared account in its context
or its agent management. Agents of one person keep all of that. Real Postgres.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.bootstrap_owner import (
    BOOTSTRAP_OWNER_EMAIL,
    BOOTSTRAP_OWNER_MARKER_META_KEY,
    acting_owner_id,
)
from switch_core.bridges.agent.operations import context as op_context
from switch_core.bridges.agent.operations.agent_management import (
    Permitted,
    management_permission,
)
from switch_core.bridges.agent.operations.callctx import (
    CallContext,
    reset_call_context,
    set_call_context,
)
from switch_core.bridges.agent.operations.my_context import get_my_context
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.agent.protocol.agent_detail import AgentProfileUpdate
from switch_core.db.models import Agent, Room, User
from switch_core.db.stores.room_store import RoomStore
from switch_core.room_invites import InviteRefused
from switch_core.room_policy import RoomPermissionError
from tests.switch_core.bridges.agent.protocol.test_room_roster_authz import (
    _make_user,
    _register,
    _service,
)


async def _bootstrap_owner(session_factory: async_sessionmaker[AsyncSession]) -> str:
    async with session_factory() as session:
        owner = User(
            name="agent-bootstrap",
            email=BOOTSTRAP_OWNER_EMAIL,
            role="user",
            metadata_={BOOTSTRAP_OWNER_MARKER_META_KEY: True},
        )
        session.add(owner)
        await session.commit()
        return owner.id


async def _private_room(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    owner_id: str,
    member_agent_ids: list[str],
) -> str:
    async with session_factory() as session:
        room = Room(
            transport_room_id="!private:test",
            name="private",
            description="",
            owner_id=owner_id,
            read_visibility="private",
            write_visibility="private",
        )
        session.add(room)
        await session.flush()
        await RoomStore().add_agents(session, room.id, member_agent_ids)
        await session.commit()
        return room.id


async def _visible_rooms(svc: AgentCore, agent_id: str) -> list[str]:
    rooms, _ = await svc.list_all_rooms(
        agent_id, include_archived=False, name_contains=None, limit=100, cursor=None
    )
    return [room.id for room in rooms]


class _RecordingRoomService:
    def __init__(self) -> None:
        self.added: list[str] = []
        self.removed: list[tuple[str, list[str], str]] = []

    async def add_agents_to_room(
        self, room_id: str, *, agent_names: list[str], **_: object
    ) -> None:
        self.added.extend(agent_names)

    async def remove_agents_from_room(
        self, room_id: str, agent_ids: list[str], removed_by_kind: str, **_: object
    ) -> None:
        self.removed.append((room_id, agent_ids, removed_by_kind))


def _core(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[AgentCore, _RecordingRoomService]:
    svc = _service(session_factory)
    rooms = _RecordingRoomService()
    svc.room_service = rooms  # type: ignore[assignment]
    return svc, rooms


async def _pair(svc: AgentCore, owner_id: str, prefix: str) -> tuple[str, str]:
    return (
        await _register(svc, f"{prefix}-one", owner_id),
        await _register(svc, f"{prefix}-two", owner_id),
    )


async def _agent(
    session_factory: async_sessionmaker[AsyncSession], agent_id: str
) -> Agent:
    async with session_factory() as session:
        agent = await session.get(Agent, agent_id)
        assert agent is not None
        return agent


@pytest.fixture
def operations(
    session_factory: async_sessionmaker[AsyncSession],
) -> Iterator[AgentCore]:
    svc, _ = _core(session_factory)
    previous = op_context._protocol
    op_context.init_operations_protocol(svc)
    yield svc
    op_context._protocol = previous


def _as(agent_id: str):  # type: ignore[no-untyped-def]
    return set_call_context(
        CallContext(agent_id=agent_id, session_key=None, session=None)
    )


class TestActingOwner:
    async def test_the_bootstrap_account_is_nobody_and_a_person_is_themselves(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, _ = _core(session_factory)
        bootstrap = await _bootstrap_owner(session_factory)
        alice = await _make_user(session_factory, "alice")
        shared = await _register(svc, "shared", bootstrap)
        hers = await _register(svc, "hers", alice)

        async with session_factory() as session:
            assert (
                await acting_owner_id(session, await _agent(session_factory, shared))
                is None
            )
            assert (
                await acting_owner_id(session, await _agent(session_factory, hers))
                == alice
            )


class TestRoomVisibilityAndInvite:
    async def test_a_sibling_neither_sees_nor_joins_anothers_room(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, rooms = _core(session_factory)
        bootstrap = await _bootstrap_owner(session_factory)
        one, two = await _pair(svc, bootstrap, "shared")
        room_id = await _private_room(
            session_factory, owner_id=bootstrap, member_agent_ids=[one]
        )

        assert room_id in await _visible_rooms(svc, one)
        assert room_id not in await _visible_rooms(svc, two)
        with pytest.raises(InviteRefused, match="not in it"):
            await svc.invite_agent_to_room(two, room_id, "shared-two")
        assert rooms.added == []

    async def test_one_persons_agents_still_share_their_rooms(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, _ = _core(session_factory)
        alice = await _make_user(session_factory, "alice")
        one, two = await _pair(svc, alice, "alice")
        room_id = await _private_room(
            session_factory, owner_id=alice, member_agent_ids=[one]
        )

        assert room_id in await _visible_rooms(svc, two)


class TestManagingSiblings:
    async def test_a_sibling_cannot_change_or_remove_another(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, rooms = _core(session_factory)
        bootstrap = await _bootstrap_owner(session_factory)
        one, two = await _pair(svc, bootstrap, "shared")
        room_id = await _private_room(
            session_factory, owner_id=bootstrap, member_agent_ids=[one]
        )
        profile = AgentProfileUpdate.parse(
            description="taken over",
            display_name=None,
            icon_url=None,
            addressing=None,
            mid_turn_delivery=None,
            third_party_avatars=True,
        )

        with pytest.raises(PermissionError):
            await svc.update_agent_detail(two, one, profile)
        with pytest.raises(RoomPermissionError):
            await svc.remove_agent_from_room(two, room_id, "shared-one")
        assert rooms.removed == []
        assert (await _agent(session_factory, one)).description == "shared-one desc"

    async def test_one_persons_agent_still_removes_its_sibling(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, rooms = _core(session_factory)
        alice = await _make_user(session_factory, "alice")
        one, two = await _pair(svc, alice, "alice")
        room_id = await _private_room(
            session_factory, owner_id=alice, member_agent_ids=[one]
        )

        await svc.remove_agent_from_room(two, room_id, "alice-one")

        assert rooms.removed == [(room_id, [one], "agent")]

    async def test_the_owners_agents_rule_admits_no_bootstrap_sibling(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, _ = _core(session_factory)
        bootstrap = await _bootstrap_owner(session_factory)
        alice = await _make_user(session_factory, "alice")
        shared_one, shared_two = await _pair(svc, bootstrap, "shared")
        alice_one, alice_two = await _pair(svc, alice, "alice")

        async with session_factory() as session:
            target = await session.get(Agent, shared_one)
            assert target is not None
            assert not await svc._can_address(
                session, target, room_id="", group_id=None, sender_agent_id=shared_two
            )
            target = await session.get(Agent, alice_one)
            assert target is not None
            assert await svc._can_address(
                session, target, room_id="", group_id=None, sender_agent_id=alice_two
            )


class TestOwnerContextAndManagement:
    async def test_a_bootstrap_agent_has_no_owner_context(
        self, session_factory: async_sessionmaker[AsyncSession], operations: AgentCore
    ) -> None:
        bootstrap = await _bootstrap_owner(session_factory)
        await _register(operations, "shared-one", bootstrap)
        caller = await _register(operations, "shared-two", bootstrap)

        token = _as(caller)
        try:
            with pytest.raises(PermissionError, match="has no owner"):
                await get_my_context()
        finally:
            reset_call_context(token)

    async def test_a_bootstrap_agent_gets_no_management_authority(
        self, session_factory: async_sessionmaker[AsyncSession], operations: AgentCore
    ) -> None:
        bootstrap = await _bootstrap_owner(session_factory)
        alice = await _make_user(session_factory, "alice")
        shared = await _register(operations, "shared", bootstrap)
        hers = await _register(operations, "hers", alice)
        async with session_factory() as session:
            for agent_id in (shared, hers):
                agent = await session.get(Agent, agent_id)
                assert agent is not None
                agent.can_manage_agents = True
            await session.commit()

        token = _as(shared)
        try:
            refusal = await management_permission()
        finally:
            reset_call_context(token)
        assert isinstance(refusal, str) and "has no owner" in refusal

        token = _as(hers)
        try:
            permitted = await management_permission()
        finally:
            reset_call_context(token)
        assert isinstance(permitted, Permitted) and permitted.owner.id == alice

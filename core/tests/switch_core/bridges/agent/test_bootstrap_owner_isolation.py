"""Agents added with the shared registration token are all owned on record by
the bootstrap account, but none of them acts for it: to every same-owner rule
they are agents nobody owns. One cannot see another's rooms, join them by
inviting itself, change or remove another, take another's name over or
register under another with the token alone, or address another through the
owner's-agents rule, or act for the shared account in its context or its
agent management. Agents of one person keep all of that. Real Postgres.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.api.handlers import (
    _require_own_parent,
    register_known_agent_endpoint,
    register_known_agents_bulk_endpoint,
)
from switch_core.bridges.agent.api.schemas import (
    BulkSubagentSpec,
    RegisterKnownAgentBulkRequest,
    RegisterKnownAgentRequest,
)
from switch_core.bridges.agent.api_key_cache import ApiKeyCache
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
from switch_core.bridges.agent.protocol.agent_core import AgentCore, AgentExistsError
from switch_core.bridges.agent.protocol.agent_detail import AgentProfileUpdate
from switch_core.bridges.agent.registration_bootstrap import (
    acting_owner_id,
    ensure_bootstrap_owner,
)
from switch_core.db.models import Agent, ApiKey, Room
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore
from switch_core.room_invites import InviteRefused
from switch_core.room_policy import RoomPermissionError
from tests.switch_core.bridges.agent.protocol.test_room_roster_authz import (
    _PROFILE,
    _make_user,
    _register,
    _service,
)


async def _bootstrap_owner(session_factory: async_sessionmaker[AsyncSession]) -> str:
    async with session_factory() as session:
        owner = await ensure_bootstrap_owner(session, UserStore())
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
    svc.api_key_cache = ApiKeyCache(ttl_seconds=0, max_entries=1)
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


async def _expire_key(
    session_factory: async_sessionmaker[AsyncSession], agent_id: str
) -> None:
    async with session_factory() as session:
        agent = await session.get(Agent, agent_id)
        assert agent is not None
        key = await session.get(ApiKey, agent.api_key_id)
        assert key is not None
        key.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await session.commit()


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


class TestOverwrite:
    async def _overwrite(
        self, svc: AgentCore, name: str, owner_id: str, current_api_key: str | None
    ) -> str:
        result = await svc.register_agent(
            name=name,
            description="replaced",
            connector_type="test",
            integration_profile=_PROFILE,
            owner_id=owner_id,
            overwrite=True,
            current_api_key=current_api_key,
        )
        return result.api_key

    async def test_the_token_alone_does_not_overwrite_a_bootstrap_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, _ = _core(session_factory)
        bootstrap = await _bootstrap_owner(session_factory)
        first = await svc.register_agent(
            name="shared",
            description="original",
            connector_type="test",
            integration_profile=_PROFILE,
            owner_id=bootstrap,
        )

        for key in (None, "not-its-key"):
            with pytest.raises(AgentExistsError, match="current API key"):
                await self._overwrite(svc, "shared", bootstrap, key)
        assert (await _agent(session_factory, first.agent_id)).description == "original"

        rotated = await self._overwrite(svc, "shared", bootstrap, first.api_key)
        assert rotated != first.api_key
        with pytest.raises(AgentExistsError, match="current API key"):
            await self._overwrite(svc, "shared", bootstrap, first.api_key)
        await self._overwrite(svc, "shared", bootstrap, rotated)

    async def test_an_expired_key_does_not_overwrite_a_bootstrap_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, _ = _core(session_factory)
        bootstrap = await _bootstrap_owner(session_factory)
        first = await svc.register_agent(
            name="shared",
            description="original",
            connector_type="test",
            integration_profile=_PROFILE,
            owner_id=bootstrap,
        )
        await _expire_key(session_factory, first.agent_id)

        with pytest.raises(AgentExistsError, match="current API key"):
            await self._overwrite(svc, "shared", bootstrap, first.api_key)

    async def test_a_person_still_overwrites_their_own_agent_without_its_key(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, _ = _core(session_factory)
        alice = await _make_user(session_factory, "alice")
        agent_id = await _register(svc, "hers", alice)

        await self._overwrite(svc, "hers", alice, None)

        assert (await _agent(session_factory, agent_id)).description == "replaced"


class TestParent:
    async def test_the_token_alone_does_not_register_under_a_bootstrap_parent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, _ = _core(session_factory)
        bootstrap = await _bootstrap_owner(session_factory)
        parent = await svc.register_agent(
            name="shared",
            description="parent",
            connector_type="test",
            integration_profile=_PROFILE,
            owner_id=bootstrap,
        )

        async with session_factory() as session:
            for key in (None, "not-its-key"):
                with pytest.raises(HTTPException, match="parent_api_key") as refused:
                    await _require_own_parent(
                        session, svc, parent.agent_id, bootstrap, key
                    )
                assert refused.value.status_code == 403
            found = await _require_own_parent(
                session, svc, parent.agent_id, bootstrap, parent.api_key
            )
            assert found.id == parent.agent_id

    async def test_a_person_still_registers_under_their_own_parent_without_its_key(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, _ = _core(session_factory)
        alice = await _make_user(session_factory, "alice")
        parent_id = await _register(svc, "hers", alice)

        async with session_factory() as session:
            found = await _require_own_parent(session, svc, parent_id, alice, None)
            assert found.id == parent_id

    async def test_an_expired_parent_key_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, _ = _core(session_factory)
        bootstrap = await _bootstrap_owner(session_factory)
        parent = await svc.register_agent(
            name="shared",
            description="parent",
            connector_type="test",
            integration_profile=_PROFILE,
            owner_id=bootstrap,
        )
        await _expire_key(session_factory, parent.agent_id)

        async with session_factory() as session:
            with pytest.raises(HTTPException, match="parent_api_key"):
                await _require_own_parent(
                    session, svc, parent.agent_id, bootstrap, parent.api_key
                )


def _bulk(parent_id: str, parent_api_key: str | None) -> RegisterKnownAgentBulkRequest:
    return RegisterKnownAgentBulkRequest(
        agent_type="claude-code",
        parent_agent_id=parent_id,
        subagents=[BulkSubagentSpec(subagent_name="reviewer", description="Reviews")],
        overwrite=True,
        parent_api_key=parent_api_key,
    )


class TestSubagentOverwrite:
    async def _parent(self, svc: AgentCore, name: str, owner_id: str):  # type: ignore[no-untyped-def]
        return await svc.register_agent(
            name=name,
            description="parent",
            connector_type="test",
            integration_profile=_PROFILE,
            owner_id=owner_id,
        )

    async def _bulk(
        self,
        svc: AgentCore,
        session_factory: async_sessionmaker[AsyncSession],
        owner_id: str,
        request: RegisterKnownAgentBulkRequest,
    ) -> str:
        async with session_factory() as session:
            response = await register_known_agents_bulk_endpoint(
                request, owner_id, svc, session
            )
        return response.results[0].api_key

    async def test_the_parents_key_overwrites_its_own_subagents(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, _ = _core(session_factory)
        bootstrap = await _bootstrap_owner(session_factory)
        parent = await self._parent(svc, "main", bootstrap)
        first = await self._bulk(
            svc, session_factory, bootstrap, _bulk(parent.agent_id, parent.api_key)
        )

        again = await self._bulk(
            svc, session_factory, bootstrap, _bulk(parent.agent_id, parent.api_key)
        )
        assert again != first
        async with session_factory() as session:
            await register_known_agent_endpoint(
                RegisterKnownAgentRequest(
                    agent_type="claude-code",
                    name="main.reviewer",
                    description="Reviews",
                    parent_agent_id=parent.agent_id,
                    overwrite=True,
                    parent_api_key=parent.api_key,
                ),
                bootstrap,
                svc,
                session,
            )

        for key in (None, "not-its-key"):
            with pytest.raises(HTTPException, match="parent_api_key") as refused:
                await self._bulk(
                    svc, session_factory, bootstrap, _bulk(parent.agent_id, key)
                )
            assert refused.value.status_code == 403

    async def test_another_parents_key_does_not_overwrite_a_subagent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        svc, _ = _core(session_factory)
        bootstrap = await _bootstrap_owner(session_factory)
        parent = await self._parent(svc, "main", bootstrap)
        other = await self._parent(svc, "other", bootstrap)
        await svc.register_agent(
            name="other.reviewer",
            description="Belongs to main",
            connector_type="test",
            integration_profile=_PROFILE,
            owner_id=bootstrap,
            parent_agent_id=parent.agent_id,
        )

        with pytest.raises(HTTPException, match="current API key") as refused:
            await self._bulk(
                svc, session_factory, bootstrap, _bulk(other.agent_id, other.api_key)
            )
        assert refused.value.status_code == 409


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

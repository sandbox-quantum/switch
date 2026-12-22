"""An agent others may address changing its owner's room when its owner asked.

Such an agent gets the "in the room" tier at most (`room_policy`), since
anyone who may address it could otherwise change the room with its owner's
rights. Where the call traces to turns that answer only the owner's own
messages (`turn_asker`), the owner asked, and the agent acts with their
rights. Against Postgres.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import owner_and_owner_agents_policy
from switch_core.bridges.agent.callctx import CallContext, CallerSession, call_context
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.config import SwitchConfig
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentSessionActivityItem,
    ApiKey,
    Client,
    Message,
    Room,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.user_store import UserStore
from switch_core.room_policy import RoomAction, RoomPermissionError
from switch_core.tenant_context import tenant_scope

ROOMS = RoomStore()
WEEKDAYS = {"cron": "0 9 * * 1-5", "run_at": None, "timezone": "Europe/London"}


def _core(session_factory: async_sessionmaker[AsyncSession]) -> AgentCore:
    core = object.__new__(AgentCore)
    core.config = SwitchConfig.model_construct()
    core.session_factory = session_factory
    core.agent_store = AgentStore()
    core.room_store = ROOMS
    core.user_store = UserStore()
    return core


async def _user(session: AsyncSession, name: str) -> User:
    user = User(
        name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@example.invalid", role="user"
    )
    session.add(user)
    await session.flush()
    return user


async def _member_client(session: AsyncSession, user: User) -> str:
    """`user` speaking in person in Switch: their member client's mxid."""
    mxid = f"@member-{user.name}-{secrets.token_hex(3)}:test"
    session.add(
        Client(
            type="member",
            transport_user_id=mxid,
            display_name=user.name,
            user_id=user.id,
        )
    )
    await session.flush()
    return mxid


async def _agent(session: AsyncSession, owner: User, *, open_to_anyone: bool) -> Agent:
    slug = uuid.uuid4().hex[:8]
    api_key = ApiKey(
        user_id=owner.id,
        key_hash=f"hash-{slug}",
        encrypted_key="enc",
        label=slug,
        type="agent",
    )
    client = Client(transport_user_id=f"@{slug}:test", display_name=slug, type="agent")
    session.add_all([api_key, client])
    await session.flush()
    agent = Agent(
        name=f"manager-{slug}",
        description="",
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={"connection_model": "always_on"},
        client_id=client.id,
        api_key_id=api_key.id,
        owner_id=owner.id,
        # No policy stored is open: anyone may address it.
        addressing_policy=None
        if open_to_anyone
        else owner_and_owner_agents_policy().model_dump(),
    )
    session.add(agent)
    await session.flush()
    return agent


class _World:
    room: Room
    agent: Agent
    ada: str
    bob: str


async def _world(
    session_factory: async_sessionmaker[AsyncSession], *, open_to_anyone: bool = True
) -> _World:
    """Ada owns a room and an agent in it; Bob may talk to that agent."""
    world = _World()
    async with session_factory() as session:
        ada = await _user(session, "ada")
        bob = await _user(session, "bob")
        world.room = Room(
            transport_room_id=f"!{uuid.uuid4().hex[:8]}:test",
            name="hub",
            description="",
            owner_id=ada.id,
            read_visibility="public",
            write_visibility="public",
        )
        session.add(world.room)
        await session.flush()
        world.agent = await _agent(session, ada, open_to_anyone=open_to_anyone)
        await ROOMS.add_agents(session, world.room.id, [world.agent.id])
        world.ada = await _member_client(session, ada)
        world.bob = await _member_client(session, bob)
        await session.commit()
    return world


async def _said(
    session_factory: async_sessionmaker[AsyncSession], room_id: str, sender: str
) -> str:
    event_id = f"$evt-{secrets.token_hex(6)}"
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        await MessageStore().create(
            session,
            Message(
                room_id=room_id,
                transport_event_id=event_id,
                sender_id=sender,
                event_type="m.room.message",
                msgtype="m.text",
                body="update the room's instructions",
                content={"msgtype": "m.text", "body": "update the room's instructions"},
            ),
            [],
        )
        await session.commit()
    return event_id


async def _turn(
    session_factory: async_sessionmaker[AsyncSession],
    world: _World,
    asked: str | None,
    *steered: str,
    session_id: str = "s-1",
) -> None:
    now = datetime.now(UTC)
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        for item_id, kind, message_id in [
            ("turn", "turn", asked),
            *[(f"user-{i}", "user-message", m) for i, m in enumerate(steered)],
        ]:
            session.add(
                AgentSessionActivityItem(
                    tenant_id=TENANT_ZERO_ID,
                    agent_id=world.agent.id,
                    session_id=session_id,
                    turn_id="turn-1",
                    item_id=item_id,
                    kind=kind,
                    revision=1,
                    status="running" if kind == "turn" else "completed",
                    title="",
                    text="",
                    room_id=world.room.id,
                    message_id=message_id,
                    delivery="steered" if kind == "user-message" else None,
                    occurred_at=now,
                )
            )
        await session.commit()


def _from_session(world: _World) -> CallContext:
    return CallContext(
        agent_id=world.agent.id,
        session_key=None,
        session=CallerSession(
            id="s-1",
            host_id="",
            epoch="",
            room_id=world.room.id,
            placed_by_controller=False,
        ),
    )


async def _configure(
    session_factory: async_sessionmaker[AsyncSession],
    world: _World,
    context: CallContext,
    action: RoomAction = "configure",
) -> None:
    with tenant_scope(TENANT_ZERO_ID), call_context(context):
        async with session_factory() as session:
            await _core(session_factory)._require_room_action(
                session, world.agent.id, world.room.id, action
            )


async def test_an_agent_others_may_address_changes_the_room_when_its_owner_asked(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = await _world(session_factory)
    await _turn(
        session_factory, world, await _said(session_factory, world.room.id, world.ada)
    )

    await _configure(session_factory, world, _from_session(world))


async def test_it_also_sets_up_schedules_when_its_owner_asked(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Schedules take the same right, and the same exception."""
    world = await _world(session_factory)
    await _turn(
        session_factory, world, await _said(session_factory, world.room.id, world.ada)
    )

    with tenant_scope(TENANT_ZERO_ID), call_context(_from_session(world)):
        view = await _core(session_factory).create_room_schedule(
            world.agent.id,
            world.room.id,
            agents=[world.agent.name],
            text="Summarise.",
            **WEEKDAYS,
        )
    assert view["set_up_by_you"] is True


async def test_someone_elses_request_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = await _world(session_factory)
    await _turn(
        session_factory, world, await _said(session_factory, world.room.id, world.bob)
    )

    with pytest.raises(RoomPermissionError, match="only when its owner alone asked"):
        await _configure(session_factory, world, _from_session(world))


async def test_a_message_steered_into_the_owners_turn_by_someone_else_refuses_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Security: a stranger's message sent into the owner's turn while it
    runs could be what asked."""
    world = await _world(session_factory)
    await _turn(
        session_factory,
        world,
        await _said(session_factory, world.room.id, world.ada),
        await _said(session_factory, world.room.id, world.bob),
    )

    with pytest.raises(RoomPermissionError, match="only when its owner alone asked"):
        await _configure(session_factory, world, _from_session(world))


async def test_without_a_turn_to_tell_it_is_refused_as_before(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """No session named, or no turn reported for it: Switch can't tell who
    asked, so the agent keeps the narrower rule."""
    world = await _world(session_factory)

    for context in (
        CallContext(agent_id=world.agent.id, session_key=None, session=None),
        _from_session(world),
    ):
        with pytest.raises(RoomPermissionError, match="takes requests from people"):
            await _configure(session_factory, world, context)


async def test_an_agent_only_its_owner_may_address_is_unchanged(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Its owner's agents may still ask it, as before: who asked is only
    looked at for an agent others may address."""
    world = await _world(session_factory, open_to_anyone=False)

    await _configure(
        session_factory,
        world,
        CallContext(agent_id=world.agent.id, session_key=None, session=None),
    )


async def test_a_turn_no_message_started_cant_tell_who_asked(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Security: a turn that began without a room message, with the owner's
    message sent into it, is not the owner's request: what started it is
    unknown."""
    world = await _world(session_factory)
    await _turn(
        session_factory,
        world,
        None,
        await _said(session_factory, world.room.id, world.ada),
    )

    with pytest.raises(RoomPermissionError, match="only when its owner alone asked"):
        await _configure(session_factory, world, _from_session(world))


async def test_a_controller_run_agent_cant_borrow_another_turns_owner_message(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """For an agent its controller runs, every turn in the room counts: one
    no message started is not made the owner's by the owner's other turn."""
    world = await _world(session_factory)
    await _turn(session_factory, world, None, session_id="s-1")
    await _turn(
        session_factory,
        world,
        await _said(session_factory, world.room.id, world.ada),
        session_id="s-2",
    )
    controller = CallContext(
        agent_id=world.agent.id,
        session_key=None,
        session=CallerSession(
            id="holder-1",
            host_id="",
            epoch="",
            room_id=world.room.id,
            placed_by_controller=True,
        ),
    )

    with pytest.raises(RoomPermissionError, match="only when its owner alone asked"):
        await _configure(session_factory, world, controller)


@pytest.mark.parametrize("action", ["archive", "remove_member", "remove_owner"])
async def test_only_settings_take_the_owners_request(
    session_factory: async_sessionmaker[AsyncSession], action: RoomAction
) -> None:
    """Archiving and taking people out wait for a confirmation of their own:
    the owner asking is not enough for them."""
    world = await _world(session_factory)
    await _turn(
        session_factory, world, await _said(session_factory, world.room.id, world.ada)
    )

    with pytest.raises(RoomPermissionError, match="can't use its owner's rights"):
        await _configure(session_factory, world, _from_session(world), action)

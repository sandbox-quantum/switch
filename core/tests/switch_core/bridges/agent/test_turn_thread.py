"""Which thread an agent's request for approval is posted in: the one its turn
under way in the room answers (`turn_thread`), or the room's root when that
can't be told. Against Postgres."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.callctx import CallContext, CallerSession, call_context
from switch_core.bridges.agent.turn_asker import TURN_STALE, turn_thread
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentSessionActivityItem,
    ApiKey,
    Client,
    Room,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.tenant_context import tenant_scope


class _World:
    agent: Agent
    room: Room
    other_room: Room


async def _world(session_factory: async_sessionmaker[AsyncSession]) -> _World:
    world = _World()
    slug = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        owner = User(name="ada", email=f"ada-{slug}@example.invalid", role="user")
        session.add(owner)
        await session.flush()
        api_key = ApiKey(
            user_id=owner.id,
            key_hash=f"hash-{slug}",
            encrypted_key="enc",
            label=slug,
            type="agent",
        )
        client = Client(
            transport_user_id=f"@{slug}:test", display_name=slug, type="agent"
        )
        world.room = Room(transport_room_id=f"!a-{slug}:test", name="a", description="")
        world.other_room = Room(
            transport_room_id=f"!b-{slug}:test", name="b", description=""
        )
        session.add_all([api_key, client, world.room, world.other_room])
        await session.flush()
        world.agent = Agent(
            name=f"helper-{slug}",
            description="",
            agent_type="always_on",
            connector_type="claude_code",
            integration_profile={"connection_model": "always_on"},
            client_id=client.id,
            api_key_id=api_key.id,
            owner_id=owner.id,
        )
        session.add(world.agent)
        await session.commit()
    return world


async def _turn(
    session_factory: async_sessionmaker[AsyncSession],
    world: _World,
    *,
    message_id: str,
    thread_id: str | None,
    session_id: str = "s-1",
    turn_id: str = "turn-1",
    room: Room | None = None,
    status: str = "running",
) -> None:
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        session.add(
            AgentSessionActivityItem(
                tenant_id=TENANT_ZERO_ID,
                agent_id=world.agent.id,
                session_id=session_id,
                turn_id=turn_id,
                item_id="turn",
                kind="turn",
                revision=1,
                status=status,
                title="",
                text="",
                room_id=(room or world.room).id,
                thread_id=thread_id,
                message_id=message_id,
                occurred_at=datetime.now(UTC),
            )
        )
        await session.commit()


def _session(
    world: _World, *, placed_by_controller: bool = False, session_id: str = "s-1"
) -> CallContext:
    return CallContext(
        agent_id=world.agent.id,
        session_key=None,
        session=CallerSession(
            id=session_id,
            host_id="",
            epoch="",
            room_id=world.room.id,
            placed_by_controller=placed_by_controller,
        ),
    )


async def _thread(
    session_factory: async_sessionmaker[AsyncSession],
    world: _World,
    context: CallContext,
) -> str | None:
    with tenant_scope(TENANT_ZERO_ID), call_context(context):
        async with session_factory() as session:
            return await turn_thread(session, world.agent, world.room.id)


async def test_a_turn_a_thread_reply_started_posts_in_that_thread(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = await _world(session_factory)
    await _turn(session_factory, world, message_id="$reply", thread_id="$root")

    assert await _thread(session_factory, world, _session(world)) == "$root"


async def test_a_turn_a_root_message_started_posts_at_the_root(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = await _world(session_factory)
    await _turn(session_factory, world, message_id="$asked", thread_id="$asked")

    assert await _thread(session_factory, world, _session(world)) is None


async def test_with_no_turn_or_no_session_it_posts_at_the_root(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Scheduled work, or a caller that named no session."""
    world = await _world(session_factory)

    assert await _thread(session_factory, world, _session(world)) is None
    await _turn(session_factory, world, message_id="$reply", thread_id="$root")
    no_session = CallContext(agent_id=world.agent.id, session_key=None, session=None)
    assert await _thread(session_factory, world, no_session) is None


async def test_turns_in_two_threads_post_at_the_root(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = await _world(session_factory)
    await _turn(session_factory, world, message_id="$r1", thread_id="$root-1")
    await _turn(
        session_factory, world, message_id="$r2", thread_id="$root-2", turn_id="turn-2"
    )

    assert await _thread(session_factory, world, _session(world)) is None


async def test_two_turns_in_one_thread_post_in_it(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = await _world(session_factory)
    await _turn(session_factory, world, message_id="$r1", thread_id="$root")
    await _turn(
        session_factory, world, message_id="$r2", thread_id="$root", turn_id="turn-2"
    )

    assert await _thread(session_factory, world, _session(world)) == "$root"


async def test_a_stale_or_ended_turn_is_not_the_one_asking(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = await _world(session_factory)
    await _turn(session_factory, world, message_id="$r1", thread_id="$old")
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        await session.execute(
            update(AgentSessionActivityItem).values(
                updated_at=datetime.now(UTC) - TURN_STALE - timedelta(minutes=1)
            )
        )
        await session.commit()
    await _turn(
        session_factory,
        world,
        message_id="$r2",
        thread_id="$done",
        turn_id="turn-2",
        status="completed",
    )

    assert await _thread(session_factory, world, _session(world)) is None

    await _turn(
        session_factory, world, message_id="$r3", thread_id="$now", turn_id="turn-3"
    )
    assert await _thread(session_factory, world, _session(world)) == "$now"


async def test_only_the_calling_sessions_turns_in_this_room_count(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    world = await _world(session_factory)
    await _turn(
        session_factory, world, message_id="$r1", thread_id="$theirs", session_id="s-2"
    )
    await _turn(
        session_factory,
        world,
        message_id="$r2",
        thread_id="$elsewhere",
        turn_id="turn-2",
        room=world.other_room,
    )

    assert await _thread(session_factory, world, _session(world)) is None


async def test_a_controller_run_agent_is_read_by_the_room(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Its controller keeps its sessions to itself: every turn of the agent in
    the room named counts."""
    world = await _world(session_factory)
    await _turn(
        session_factory, world, message_id="$r1", thread_id="$root", session_id="s-9"
    )

    context = _session(world, placed_by_controller=True, session_id="unknown")
    assert await _thread(session_factory, world, context) == "$root"

"""Where an agent's request for its owner's approval is posted, and whom it
tags: every kind (`hold_*`) is posted in the thread the asking agent's turn
answers, or at the room's root when there is none, and mentions the owner by
the account they have claimed on the room's platform, or names them where
they have claimed none. Against Postgres."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.addressing import AddressingRule
from switch_core.bridges.agent import agent_change_requests as acr
from switch_core.bridges.agent.callctx import CallContext, CallerSession, call_context
from switch_core.bridges.agent.protocol.agent_management import (
    CheckedPlacement,
    NewManagedAgent,
)
from switch_core.clients.actor import SystemActor
from switch_core.clients.admin_messages import AGENT_CHANGE_KEY, APPROVER_MENTION_KEY
from switch_core.clients.agent_admin import AgentRequests
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentSessionActivityItem,
    ApiKey,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    Room,
    User,
)
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.plugins.packages import Brings, GoingLive


class _Admin:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    async def send_admin(self, room_id: str, body: str, **kw: Any) -> str:
        self.posts.append({"room": room_id, "body": body, **kw})
        return f"$notice-{len(self.posts)}"


class _World:
    owner: User
    caller: Agent
    target: Agent
    room: Room
    admin: _Admin
    protocol: SimpleNamespace


async def _agent(session: AsyncSession, owner: User, name: str) -> Agent:
    slug = uuid.uuid4().hex[:8]
    api_key = ApiKey(
        user_id=owner.id,
        key_hash=f"hash-{slug}",
        encrypted_key="enc",
        label=slug,
        type="agent",
    )
    client = Client(transport_user_id=f"@{name}:test", display_name=name, type="agent")
    session.add_all([api_key, client])
    await session.flush()
    agent = Agent(
        name=name,
        description="",
        agent_type="always_on",
        connector_type="claude_code",
        integration_profile={"connection_model": "always_on"},
        client_id=client.id,
        api_key_id=api_key.id,
        owner_id=owner.id,
    )
    session.add(agent)
    await session.flush()
    return agent


async def _world(
    session_factory: async_sessionmaker[AsyncSession], *, handle: str | None
) -> _World:
    """Ada's agents `planner` (which asks) and `builder` in a room, bridged
    to a platform where Ada has claimed `handle`, or to none."""
    world = _World()
    async with session_factory() as session:
        world.owner = User(name="Ada", email="ada@example.invalid", role="user")
        session.add(world.owner)
        await session.flush()
        bridge_id = None
        if handle is not None:
            bridge_client = Client(
                transport_user_id="@mm-bridge:test", display_name="mm", type="bridge"
            )
            person = Client(
                transport_user_id="@mm-ada:test", display_name=handle, type="user"
            )
            session.add_all([bridge_client, person])
            await session.flush()
            bridge = CollaborationBridge(
                type="mattermost",
                display_name="MM",
                client_id=bridge_client.id,
                status="active",
            )
            session.add(bridge)
            await session.flush()
            account = ExternalUser(
                bridge_id=bridge.id,
                external_user_id="U-ada",
                external_username=handle,
                client_id=person.id,
            )
            session.add(account)
            await session.flush()
            session.add(
                ExternalUserClaim(
                    external_user_id=account.id,
                    user_id=world.owner.id,
                    verified_at=datetime.now(UTC),
                )
            )
            bridge_id = bridge.id
        world.room = Room(
            transport_room_id="!desk:test",
            name="desk",
            description="",
            bridge_id=bridge_id,
        )
        session.add(world.room)
        await session.flush()
        world.caller = await _agent(session, world.owner, "planner")
        world.target = await _agent(session, world.owner, "builder")
        await session.commit()
    world.admin = _Admin()
    actor = object.__new__(SystemActor)
    actor.send_admin = world.admin.send_admin  # type: ignore[method-assign]
    world.protocol = SimpleNamespace(
        session_factory=session_factory,
        agent_store=AgentStore(),
        room_store=RoomStore(),
        agent_requests=AgentRequests(session_factory=session_factory),
        client_lifecycle=SimpleNamespace(
            get_by_type=lambda client_type, _tenant: (
                [actor] if client_type == "admin" else []
            )
        ),
    )
    return world


async def _turn(
    session_factory: async_sessionmaker[AsyncSession],
    world: _World,
    *,
    message_id: str,
    thread_id: str,
) -> None:
    async with session_factory() as session:
        session.add(
            AgentSessionActivityItem(
                tenant_id=TENANT_ZERO_ID,
                agent_id=world.caller.id,
                session_id="s-1",
                turn_id="turn-1",
                item_id="turn",
                kind="turn",
                revision=1,
                status="running",
                title="",
                text="",
                room_id=world.room.id,
                thread_id=thread_id,
                message_id=message_id,
                occurred_at=datetime.now(UTC),
            )
        )
        await session.commit()


def _as_caller(world: _World) -> CallContext:
    return CallContext(
        agent_id=world.caller.id,
        session_key="s-1",
        session=CallerSession(
            id="s-1",
            host_id="",
            epoch="",
            room_id=world.room.id,
            placed_by_controller=False,
        ),
    )


Hold = Callable[[_World], Awaitable[dict[str, Any]]]


def _common(world: _World) -> dict[str, Any]:
    return {
        "room_id": world.room.id,
        "caller_id": world.caller.id,
        "owner": world.owner,
    }


async def _nothing() -> None:
    return None


HOLDS: dict[str, Hold] = {
    "agent_change": lambda w: acr.hold_change(
        w.protocol,  # type: ignore[arg-type]
        None,
        **_common(w),
        agent_id=w.target.id,
        changes=None,
        addressing="anyone",
        managed_now=None,
        policy_now=None,
        confirming=("addressing",),
    ),
    "new_agent": lambda w: acr.hold_new_agent(
        w.protocol,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        **_common(w),
        spec=NewManagedAgent(
            name="scout",
            description="",
            display_name=None,
            icon_url=None,
            machine="laptop",
            provider="claude",
            model=None,
            advanced_config={},
            instructions="",
            directory=None,
            auto_mode=True,
            auto_approve=True,
            isolation="shared",
            start=True,
        ),
        placement=CheckedPlacement(
            machine_id="m-1", machine_name="laptop", workspaces_dir="/work/"
        ),
        confirming=("auto_approve",),
    ),
    "service_grant": lambda w: acr.hold_service_grant(
        w.protocol,  # type: ignore[arg-type]
        **_common(w),
        agent=w.target,
        service="github",
        access="read",
        resources={},
        apply=_nothing,
    ),
    "skill_attach": lambda w: acr.hold_skill_attach(
        w.protocol,  # type: ignore[arg-type]
        **_common(w),
        agent=w.target,
        skill_id="skill-1",
        skill_slug="release",
        skill_title="Release",
        skill_owner_label="Ben",
        has_scripts=True,
        files=["run.sh"],
        attach_digest="d",
        url=None,
    ),
    "addressing_rule": lambda w: acr.hold_addressing_rule(
        w.protocol,  # type: ignore[arg-type]
        **_common(w),
        agent=w.target,
        rule=AddressingRule(),
        who=[],
        where="everywhere",
    ),
    "room_settings": lambda w: acr.hold_room_settings(
        w.protocol,  # type: ignore[arg-type]
        **_common(w),
        agent=w.caller,
        settings={"model": "opus"},
        was=None,
    ),
    "plugin_version_live": lambda w: acr.hold_plugin_version_live(
        w.protocol,  # type: ignore[arg-type]
        **_common(w),
        going=GoingLive(
            version=SimpleNamespace(  # type: ignore[arg-type]
                slug="studio", version=1, published_by_name="planner", note=None
            ),
            brings=Brings(
                item_types=("page",),
                room_kinds=(),
                actions=(),
                hosted=True,
                kept=True,
                store_url=None,
            ),
            installed=None,
            live_version=None,
        ),
    ),
}


@pytest.mark.parametrize("kind", sorted(HOLDS))
async def test_a_request_from_a_thread_is_posted_in_it_and_tags_the_owner(
    session_factory: async_sessionmaker[AsyncSession], kind: str
) -> None:
    world = await _world(session_factory, handle="ada.mm")
    await _turn(session_factory, world, message_id="$reply", thread_id="$asked")

    with call_context(_as_caller(world)):
        await HOLDS[kind](world)

    [post] = world.admin.posts
    assert post["thread_root_id"] == "$asked"
    assert "@ada.mm can reply `!agent-change" in post["body"]
    extra = post["extra_content"]
    assert extra[AGENT_CHANGE_KEY]["text"].endswith("Only @ada.mm can approve")
    assert extra[AGENT_CHANGE_KEY]["owner"] == "Ada"
    assert extra[APPROVER_MENTION_KEY] == {"handle": "ada.mm", "name": "Ada"}
    held = await world.protocol.agent_requests.waiting_change_async(
        world.room.id, extra[AGENT_CHANGE_KEY]["agent"]
    )
    assert held is not None
    assert (held.thread_root_id, held.notice_event_id) == ("$asked", "$notice-1")


@pytest.mark.parametrize("kind", sorted(HOLDS))
async def test_a_request_from_a_root_message_is_posted_at_the_root(
    session_factory: async_sessionmaker[AsyncSession], kind: str
) -> None:
    """An owner with no account on the room's platform is named, not tagged."""
    world = await _world(session_factory, handle=None)
    await _turn(session_factory, world, message_id="$asked", thread_id="$asked")

    with call_context(_as_caller(world)):
        await HOLDS[kind](world)

    [post] = world.admin.posts
    assert post["thread_root_id"] is None
    assert "Ada can reply `!agent-change" in post["body"]
    assert "@" not in post["body"].split("\n")[-1]
    extra = post["extra_content"]
    assert extra[AGENT_CHANGE_KEY]["text"].endswith("Only Ada can approve")
    assert APPROVER_MENTION_KEY not in extra


async def test_without_a_turn_under_way_it_is_posted_at_the_root(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Scheduled work no person's message started."""
    world = await _world(session_factory, handle="ada.mm")

    with call_context(_as_caller(world)):
        await HOLDS["room_settings"](world)

    [post] = world.admin.posts
    assert post["thread_root_id"] is None
    assert post["extra_content"][AGENT_CHANGE_KEY]["text"].endswith(
        "Only @ada.mm can approve"
    )

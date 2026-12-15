"""Code-level property tests for Phase 3 Rooms, Visibility, Schedules, and
Moderation properties:

- `rooms.yaml-reconcile-idempotent` (currently `proposed`; template parse helper below)
- `rooms.schedule-fires-once`
- `rooms.visibility-enforced`
- `rooms.moderation-and-suspension-enforced`
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.authz import Principal
from switch_core.clients.actor import SystemActor
from switch_core.db.models import (
    Agent,
    AgentEventRow,
    ApiKey,
    Client,
    Message,
    Room,
    RoomSchedule,
    User,
    room_agents,
)
from switch_core.db.stores.room_schedule_store import RoomScheduleStore
from switch_core.room_policy import (
    RoomCaller,
    allows,
    visibility_for_channel,
    visible_from_outside,
)
from switch_core.room_read_only import (
    RoomReadOnly,
    read_only_state,
    require_postable,
)
from switch_core.room_schedules import RoomScheduler, ScheduleLimits, next_cron_run
from switch_core.rooms_yaml import ParamSpec, RoomSpec, interpolate, resolve_params
from tests.switch_core.delivery.test_conversation_journeys import ON, Journey
from tests.switch_core.delivery.world import World, make_world

NOW = datetime(2026, 11, 4, 9, 0, tzinfo=UTC)


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession]) -> World:
    return await make_world(session_factory)


@dataclass
class _RoomFacts:
    id: str
    name: str
    read_visibility: str
    owner_id: str | None
    channel_type: str | None = None
    external_channel_id: str | None = None


@given(
    room_name=st.from_regex(r"[a-z][a-z0-9-]{2,14}", fullmatch=True),
    description=st.text(
        alphabet=st.characters(
            whitelist_categories=("Ll", "Lu", "Nd"), whitelist_characters=" -_"
        ),
        min_size=1,
        max_size=40,
    ).filter(lambda s: s.strip() != ""),
    agents=st.lists(
        st.from_regex(r"[a-z][a-z0-9-]{2,10}", fullmatch=True),
        min_size=1,
        max_size=4,
        unique=True,
    ),
)
def test_rooms_yaml_parse_and_resolve_is_idempotent(
    room_name: str, description: str, agents: list[str]
) -> None:
    """Parsing, resolving parameters, interpolating, and serializing a
    `rooms.yaml` spec repeatedly converges to the same normalized `RoomSpec`
    with `{env}` substituted cleanly."""
    declared = {
        "env": ParamSpec(type="string", default="prod"),
    }
    raw = {
        "name": f"{room_name}-{{env}}",
        "description": description,
        "agents": list(agents),
    }

    def _reconcile_once(doc: dict[str, object]) -> dict[str, object]:
        resolved = resolve_params(declared, {"env": "prod"})
        interpolated = interpolate(doc, resolved)
        spec = RoomSpec.model_validate(interpolated)
        dumped = yaml.safe_load(yaml.safe_dump(spec.model_dump(mode="json")))
        return RoomSpec.model_validate(dumped).model_dump(mode="json")

    first = _reconcile_once(raw)
    second = _reconcile_once(first)
    third = _reconcile_once(second)
    assert first["name"] == f"{room_name}-prod"
    assert first == second == third
    assert len(first["agents"]) == len(set(first["agents"])) == len(agents)


@pytest.mark.property("rooms.schedule-fires-once")
async def test_two_room_schedulers_fire_due_slot_at_most_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """When two `RoomScheduler` replicas run `fire_due(NOW)` concurrently
    against the same Postgres database, the due slot is claimed and posted
    exactly once (catching any bug where a replica posts after losing claim)."""
    store = RoomScheduleStore()
    slug = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        user = User(name=slug, email=f"{slug}@test", role="admin", password_hash="x")
        room = Room(
            transport_room_id=f"!{slug}:test",
            name=f"s-{slug}",
            description="",
            owner_id=None,
        )
        client = Client(
            transport_user_id=f"@sched-agent-{slug}:test",
            display_name="Sched Agent",
            type="agent",
        )
        session.add_all([user, room, client])
        await session.flush()
        room.owner_id = user.id
        key = ApiKey(
            user_id=user.id,
            key_hash=uuid.uuid4().hex,
            encrypted_key="",
            label=f"sched-{slug}",
            type="agent",
        )
        session.add(key)
        await session.flush()
        agent = Agent(
            name=f"sched-agent-{slug}",
            description="sched",
            agent_type="session_addressable",
            connector_type="mcp",
            integration_profile={},
            client_id=client.id,
            api_key_id=key.id,
            owner_id=user.id,
        )
        session.add(agent)
        await session.flush()
        await session.execute(
            insert(room_agents).values(room_id=room.id, agent_id=agent.id)
        )
        schedule = await store.create(
            session,
            RoomSchedule(
                room_id=room.id,
                author_id=user.id,
                agent_ids=[agent.id],
                text="Hourly digest",
                cron="0 9 * * *",
                timezone="UTC",
                paused=False,
                next_run_at=NOW,
            ),
        )
        await session.commit()
        schedule_id = schedule.id

    posted: list[tuple[str, str]] = []
    admin_actor = MagicMock(spec=SystemActor)
    admin_actor.send_platform_message = AsyncMock(
        side_effect=lambda room_id, body, **_kw: posted.append((room_id, body))
    )
    lifecycle = MagicMock()
    lifecycle.get_by_type.return_value = [admin_actor]

    limits = ScheduleLimits(
        per_room=20,
        per_workspace=200,
        max_agents=20,
        min_interval=timedelta(minutes=1),
        posts_burst=10,
        posts_per_minute=60.0,
        runs_per_workspace_per_pass=50,
    )
    sched_a = RoomScheduler(session_factory, lifecycle, limits, clock=lambda: 0.0)
    sched_b = RoomScheduler(session_factory, lifecycle, limits, clock=lambda: 0.0)

    await asyncio.gather(sched_a.fire_due(NOW), sched_b.fire_due(NOW))
    # Running a third pass at the same NOW must also post nothing.
    await sched_a.fire_due(NOW)

    assert len(posted) == 1, posted

    following = next_cron_run("0 9 * * *", "UTC", NOW)
    async with session_factory() as session:
        row = await session.scalar(
            select(RoomSchedule).where(RoomSchedule.id == schedule_id)
        )
        assert row is not None
        assert row.next_run_at == following
        assert row.last_run_at == NOW


@pytest.mark.property("rooms.visibility-enforced")
@given(
    channel_type=st.sampled_from(["channel_public", "channel_private", "direct"]),
    is_admin=st.booleans(),
    is_member=st.booleans(),
    is_owner=st.booleans(),
)
def test_room_visibility_rules_enforce_private_and_direct_boundaries(
    channel_type: str, is_admin: bool, is_member: bool, is_owner: bool
) -> None:
    """Private and direct rooms are never visible from outside to non-members
    (even workspace admins), whereas owners and members can read them."""
    vis = visibility_for_channel(channel_type)
    if channel_type in {"channel_private", "direct"}:
        assert vis == "private"
    else:
        assert vis == "public"

    owner_id = "user-owner"
    caller_id = owner_id if is_owner else "user-other"
    principal = Principal(
        id=caller_id,
        is_admin=is_admin,
        is_operator=False,
    )
    room = _RoomFacts(
        id="room-1",
        name="r",
        read_visibility=vis,
        owner_id=owner_id,
        channel_type=channel_type,
        external_channel_id="ext-chan-1",
    )

    outside = visible_from_outside(principal, room)
    if vis == "private" and not is_owner:
        assert outside is False
    elif vis == "public":
        assert outside is True

    caller = RoomCaller(principal=principal, in_room=is_member, room_admin=False)
    can_read = allows(caller, room, "read")
    if vis == "private" and not is_member and not is_owner:
        assert can_read is False
    if is_member or is_owner:
        assert can_read is True


@pytest.mark.property("rooms.moderation-and-suspension-enforced")
@given(
    frozen=st.booleans(),
    archived=st.booleans(),
)
def test_frozen_takes_precedence_over_archived_in_read_only_state(
    frozen: bool, archived: bool
) -> None:
    """`read_only_state` reports `'frozen'` whenever `frozen_at` is set (even
    if `archived_at` is also set), `'archived'` when only `archived_at` is set,
    and `None` otherwise."""
    room = Room(
        transport_room_id="!mod:test",
        name="moderated-room",
        description="",
        frozen_at=NOW if frozen else None,
        archived_at=NOW if archived else None,
    )
    state = read_only_state(room)
    if frozen:
        assert state == "frozen"
        with pytest.raises(RoomReadOnly):
            require_postable(room)
    elif archived:
        assert state == "archived"
        with pytest.raises(RoomReadOnly):
            require_postable(room)
    else:
        assert state is None
        require_postable(room)


@pytest.mark.property("rooms.moderation-and-suspension-enforced")
@pytest.mark.parametrize("mode", ["frozen", "archived"])
async def test_router_refuses_writes_to_frozen_and_archived_rooms(
    world: World, mode: str
) -> None:
    """Writing a message through the real delivery router (`MessageRouter.store`)
    to a frozen or archived room raises `RoomReadOnly` and adds zero rows to
    `messages` or `agent_events`."""
    journey = await Journey(world, ON).start()

    async with world.session_factory() as session:
        field = {"frozen_at": NOW} if mode == "frozen" else {"archived_at": NOW}
        await session.execute(
            update(Room).where(Room.id == world.room_id).values(**field)
        )
        await session.commit()
        msgs_before = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.room_id == world.room_id)
        )
        events_before = await session.scalar(
            select(func.count())
            .select_from(AgentEventRow)
            .where(AgentEventRow.room_id == world.room_id)
        )

    with pytest.raises(RoomReadOnly):
        await journey.say("bob", "Hey @reviewer wake up", at=10)

    async with world.session_factory() as session:
        msgs_after = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.room_id == world.room_id)
        )
        events_after = await session.scalar(
            select(func.count())
            .select_from(AgentEventRow)
            .where(AgentEventRow.room_id == world.room_id)
        )
    assert msgs_after == msgs_before
    assert events_after == events_before

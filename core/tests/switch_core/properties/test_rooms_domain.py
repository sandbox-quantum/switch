"""Code-level property tests for Phase 3 Rooms, Visibility, Schedules, and
Moderation properties:

- `rooms.yaml-reconcile-idempotent`
- `rooms.schedule-fires-once`
- `rooms.visibility-enforced`
- `rooms.moderation-and-suspension-enforced`
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
import yaml
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.authz import Principal
from switch_core.db.models import Room, RoomSchedule, User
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
    written_regardless,
)
from switch_core.room_schedules import next_cron_run
from switch_core.rooms_yaml import ParamSpec, RoomSpec, interpolate, resolve_params

NOW = datetime(2026, 11, 4, 9, 0, tzinfo=UTC)


@dataclass
class _RoomFacts:
    id: str
    name: str
    read_visibility: str
    owner_id: str | None
    channel_type: str | None = None
    external_channel_id: str | None = None


@pytest.mark.property("rooms.yaml-reconcile-idempotent")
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
    `rooms.yaml` spec repeatedly converges to the exact same normalized
    `RoomSpec` with no duplicate agents or drift."""
    declared = {
        "env": ParamSpec(type="string", default="prod"),
    }
    raw = {
        "name": f"{room_name}-${{env}}",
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
    assert first == second == third
    assert len(first["agents"]) == len(set(first["agents"])) == len(agents)


@pytest.mark.property("rooms.schedule-fires-once")
async def test_competing_schedule_claims_fire_at_most_once_per_slot(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """When multiple replicas race to claim the same due `RoomSchedule` slot,
    exactly one claim wins and advances `next_run_at` via `cronsim`."""
    store = RoomScheduleStore()
    slug = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        room = Room(transport_room_id=f"!{slug}:test", name=f"s-{slug}", description="")
        user = User(name=slug, email=f"{slug}@test", role="user", password_hash="x")
        session.add_all([room, user])
        await session.flush()
        schedule = await store.create(
            session,
            RoomSchedule(
                room_id=room.id,
                author_id=user.id,
                agent_ids=["agent-1"],
                text="Hourly digest",
                cron="0 9 * * *",
                timezone="UTC",
                paused=False,
                next_run_at=NOW,
            ),
        )
        await session.commit()
        schedule_id = schedule.id

    following = next_cron_run("0 9 * * *", "UTC", NOW)
    assert following > NOW

    async def _try_claim() -> bool:
        async with session_factory() as s:
            won = await store.claim(
                s, schedule_id, due_at=NOW, next_run_at=following, fired_at=NOW
            )
            await s.commit()
            return won

    results = await asyncio.gather(_try_claim(), _try_claim(), _try_claim())
    assert sum(1 for r in results if r) == 1

    # Re-claiming the same due_at slot after advancement always loses.
    assert await _try_claim() is False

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

    # Outsider visibility: private/direct rooms are hidden from non-owners, even admins.
    outside = visible_from_outside(principal, room)
    if vis == "private" and not is_owner:
        assert outside is False
    elif vis == "public":
        assert outside is True

    # Read action: requires membership, ownership, or public visibility.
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
def test_frozen_and_archived_rooms_refuse_posting(frozen: bool, archived: bool) -> None:
    """A room with `frozen_at` or `archived_at` set is read-only: `require_postable`
    raises `RoomReadOnly` and ordinary `m.room.message` rows are never
    `written_regardless`."""
    room = Room(
        transport_room_id="!mod:test",
        name="moderated-room",
        description="",
        frozen_at=NOW if frozen else None,
        archived_at=NOW if archived else None,
    )
    state = read_only_state(room)
    if frozen or archived:
        assert state in {"frozen", "archived"}
        with pytest.raises(RoomReadOnly):
            require_postable(room)
        assert written_regardless("m.room.message") is False
    else:
        assert state is None
        require_postable(room)

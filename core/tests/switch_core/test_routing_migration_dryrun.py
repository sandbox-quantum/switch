"""The routing migration's dry run: what it says each room becomes, read
only."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import Room
from switch_core.decision.routing import RoomRouting, RoutingMode
from switch_core.routing_migration_dryrun import plan_room, run

NAMES = {"a-1": "helper"}
IN_ROOM = frozenset({"a-1"})


class TestThePlan:
    def test_an_assigned_agent_with_auto_route_on_is_one_agent_with_a_note(
        self,
    ) -> None:
        plan = plan_room(
            {"main_agent_id": "a-1", "auto_route_on": True},
            agent_names=NAMES,
            room_agent_ids=IN_ROOM,
        )

        assert plan.after == RoomRouting(RoutingMode.ONE_AGENT, "a-1")
        assert not plan.already
        assert plan.notes == (
            "auto-route was on too, and did not act while the agent was "
            "assigned; it is dropped",
        )

    def test_an_assigned_agent_that_left_or_is_gone(self) -> None:
        left = plan_room(
            {"main_agent_id": "a-1"}, agent_names=NAMES, room_agent_ids=frozenset()
        )
        gone = plan_room(
            {"main_agent_id": "a-2"}, agent_names=NAMES, room_agent_ids=IN_ROOM
        )

        assert left.notes == (
            "the assigned agent is not in the room, so nobody receives",
        )
        assert gone.notes == (
            "the assigned agent no longer exists, so nobody receives",
        )

    def test_follow_ups_off_that_no_longer_applies_is_noted(self) -> None:
        auto = plan_room(
            {"auto_route_on": True, "follow_ups_off": True},
            agent_names=NAMES,
            room_agent_ids=IN_ROOM,
        )
        unchosen = plan_room(
            {"follow_ups_off": True}, agent_names=NAMES, room_agent_ids=IN_ROOM
        )

        assert auto.after == RoomRouting(RoutingMode.AUTO_ROUTE, None)
        assert "under Auto-route they do" in auto.notes[0]
        assert unchosen.after is None
        assert "follows the defaults" in unchosen.notes[0]

    def test_plain_cases_have_no_notes(self) -> None:
        for metadata, after in (
            (None, None),
            ({}, None),
            ({"auto_route_on": False}, RoomRouting(RoutingMode.FOLLOW_UPS, None)),
            (
                {"auto_route_on": False, "follow_ups_off": True},
                RoomRouting(RoutingMode.MENTIONS_ONLY, None),
            ),
        ):
            plan = plan_room(metadata, agent_names=NAMES, room_agent_ids=IN_ROOM)
            assert plan.after == after
            assert plan.notes == ()

    def test_a_room_already_migrated(self) -> None:
        plan = plan_room(
            {"routing": {"mode": "follow_ups", "agent_id": None}},
            agent_names=NAMES,
            room_agent_ids=IN_ROOM,
        )

        assert plan.already
        assert plan.after == RoomRouting(RoutingMode.FOLLOW_UPS, None)


async def test_the_report_names_every_room_and_changes_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    tag = uuid.uuid4().hex[:8]
    async with session_factory() as session:
        for name, metadata in (
            (f"plain-{tag}", None),
            (f"off-{tag}", {"auto_route_on": False, "follow_ups_off": True}),
            (f"on-{tag}", {"auto_route_on": True}),
        ):
            session.add(
                Room(
                    transport_room_id=f"!{name}:test",
                    name=name,
                    description="d",
                    metadata_=metadata,
                )
            )
        await session.commit()

    lines = await run(session_factory)
    text = "\n".join(lines)

    assert f"  off-{tag} (" in text
    assert "after:  mentions_only" in text
    assert "after:  auto_route" in text
    assert "after:  no own mode: follows the workspace default" in text
    assert lines[-1].startswith("Rooms by routing after the migration: ")
    async with session_factory() as session:
        stored = (
            await session.scalars(select(Room).where(Room.name == f"on-{tag}"))
        ).one()
        assert stored.metadata_ == {"auto_route_on": True}

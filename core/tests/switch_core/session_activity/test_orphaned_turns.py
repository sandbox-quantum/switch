"""A turn left queued or running by a host that went away is ended once its
agent is offline and nothing in it has moved for a while; a turn of an agent
that is still connected, or still moving, is left alone."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import update

from switch_core.db.models import (
    AgentConnectionRecord,
    AgentSessionActivityItem,
    AgentSessionPlacement,
    SwitchCoreProcess,
)
from switch_core.session_activity.maintenance import end_orphaned_turns_once
from switch_core.session_activity.service import (
    ORPHANED_TURN_TEXT,
    Question,
    QuestionOption,
)
from switch_core.sessions.contract import ORPHANED_SUBAGENT_TEXT

from .conftest import AGENT, make_room


async def _turn(service, session_id: str, status: str) -> None:
    await service.report_item(
        AGENT,
        session_id,
        turn_id="turn-1",
        item_id="turn",
        kind="turn",
        revision=3,
        status=status,
        title="Working",
        text="",
        command_id=None,
        room_id=None,
        thread_id=None,
        message_id=None,
        occurred_at=datetime.now(UTC),
        usage=[],
    )


async def _quiet(session_factory, session_id: str, minutes: int = 40) -> None:
    async with session_factory() as db, db.begin():
        await db.execute(
            update(AgentSessionActivityItem)
            .where(AgentSessionActivityItem.session_id == session_id)
            .values(updated_at=datetime.now(UTC) - timedelta(minutes=minutes))
        )


async def _connect(session_factory) -> str:
    """A live connection for the agent, on a process holding its lease."""
    process_id = f"proc-{uuid.uuid4().hex[:8]}"
    connection_id = f"conn-{uuid.uuid4().hex[:8]}"
    async with session_factory() as db, db.begin():
        db.add(SwitchCoreProcess(id=process_id))
        await db.flush()
        db.add(
            AgentConnectionRecord(
                id=connection_id,
                agent_id=AGENT,
                process_id=process_id,
                incarnation=1,
                scope="all",
                delivery_filter="addressed",
                spawn_capable=False,
                transport="sse",
            )
        )
    return connection_id


async def _status(service, session_id: str) -> tuple[str, int, str]:
    [row] = await service.turn_items(AGENT, session_id, "turn-1")
    return row.status, row.revision, row.text


async def test_an_offline_agents_quiet_turn_is_ended(service, session_factory) -> None:
    await _turn(service, "gone", "running")
    await _turn(service, "moving", "running")
    await _turn(service, "done", "completed")
    await _quiet(session_factory, "gone")
    await _quiet(session_factory, "done")

    await end_orphaned_turns_once(session_factory)
    assert await _status(service, "gone") == ("interrupted", 4, ORPHANED_TURN_TEXT)
    assert (await _status(service, "moving"))[0] == "running"
    assert (await _status(service, "done"))[0] == "completed"


async def test_background_work_left_by_a_session_that_went_away_is_cleared(
    service, session_factory
) -> None:
    """A finished turn still showing background work keeps its status up; once
    its session is gone, nothing will report that work ending."""
    task = {"task_id": "b1", "description": "Watch the build", "kind": "shell"}
    for session_id in ("gone", "moving"):
        await service.report_item(
            AGENT,
            session_id,
            turn_id="turn-1",
            item_id="turn",
            kind="turn",
            revision=3,
            status="completed",
            title="Working",
            text="",
            command_id=None,
            room_id=None,
            thread_id=None,
            message_id=None,
            occurred_at=datetime.now(UTC),
            usage=[],
            background=[task],
        )
    await _quiet(session_factory, "gone")

    await end_orphaned_turns_once(session_factory)
    [gone] = await service.turn_items(AGENT, "gone", "turn-1")
    assert (gone.status, gone.revision, gone.background) == ("completed", 4, [])
    [moving] = await service.turn_items(AGENT, "moving", "turn-1")
    assert moving.background == [task]

    await end_orphaned_turns_once(session_factory)
    [again] = await service.turn_items(AGENT, "gone", "turn-1")
    assert again.revision == 4


async def test_a_turn_waiting_on_an_answer_is_not_ended(
    service, session_factory
) -> None:
    """Quiet because nobody has answered yet, not because the host went away."""
    await _turn(service, "asking", "running")
    await service.open_approval(
        AGENT,
        "asking",
        request_id="req-1",
        turn_id="turn-1",
        kind="questions",
        title="Create it?",
        detail=None,
        options=[],
        questions=[
            Question(
                id="q",
                title="Confirm",
                prompt="",
                options=[QuestionOption("yes", "Create it", None)],
                multi_select=False,
                allow_custom_answer=False,
            )
        ],
        room_id=None,
        thread_id=None,
        expires_at=None,
    )
    await _quiet(session_factory, "asking")

    await end_orphaned_turns_once(session_factory)
    assert (await _status(service, "asking"))[0] == "running"


async def test_a_connected_agent_keeps_a_turn_its_session_is_still_on(
    service, session_factory
) -> None:
    connection_id = await _connect(session_factory)
    async with session_factory() as db, db.begin():
        room_id = await make_room(db, member=AGENT)
        db.add(
            AgentSessionPlacement(
                agent_id=AGENT,
                session_id="placed",
                room_id=room_id,
                connection_id=connection_id,
            )
        )
    await _turn(service, "placed", "running")
    await _turn(service, "recent", "running")
    await _quiet(session_factory, "placed")
    await _quiet(session_factory, "recent", minutes=20)

    await end_orphaned_turns_once(session_factory)
    assert (await _status(service, "placed"))[0] == "running"
    assert (await _status(service, "recent"))[0] == "running"


async def test_a_connected_agents_dead_session_has_its_turn_ended(
    service, session_factory
) -> None:
    await _connect(session_factory)
    await _turn(service, "faulted", "running")
    await _quiet(session_factory, "faulted")

    await end_orphaned_turns_once(session_factory)
    assert (await _status(service, "faulted"))[0] == "interrupted"


async def _place_on_closed_connection(session_factory, session_id: str) -> None:
    """The session placed over a connection that has since closed, as when its
    agent is stopped; the process holding it is still up, so the placement
    stays for routing."""
    connection_id = await _connect(session_factory)
    async with session_factory() as db, db.begin():
        room_id = await make_room(db, member=AGENT)
        db.add(
            AgentSessionPlacement(
                agent_id=AGENT,
                session_id=session_id,
                room_id=room_id,
                connection_id=connection_id,
            )
        )
        await db.execute(
            update(AgentConnectionRecord)
            .where(AgentConnectionRecord.id == connection_id)
            .values(closed_at=datetime.now(UTC), close_reason="closed")
        )


async def test_a_stopped_agents_turn_is_ended_though_its_placement_stays(
    service, session_factory
) -> None:
    await _place_on_closed_connection(session_factory, "stopped")
    await _turn(service, "stopped", "running")
    await _quiet(session_factory, "stopped", minutes=15)

    await end_orphaned_turns_once(session_factory)
    assert await _status(service, "stopped") == (
        "interrupted",
        4,
        ORPHANED_TURN_TEXT,
    )


async def test_a_closed_placement_of_a_still_connected_agent_waits_the_longer_window(
    service, session_factory
) -> None:
    await _place_on_closed_connection(session_factory, "stopped")
    await _connect(session_factory)
    await _turn(service, "stopped", "running")
    await _quiet(session_factory, "stopped", minutes=15)

    await end_orphaned_turns_once(session_factory)
    assert (await _status(service, "stopped"))[0] == "running"

    await _quiet(session_factory, "stopped", minutes=40)
    await end_orphaned_turns_once(session_factory)
    assert (await _status(service, "stopped"))[0] == "interrupted"


async def _child(service, session_id: str) -> None:
    await service.report_item(
        AGENT,
        session_id,
        turn_id="turn-1",
        item_id="child",
        kind="tool-activity",
        subagent=True,
        revision=1,
        status="in-progress",
        title="Research the API",
        text="",
        command_id=None,
        room_id=None,
        thread_id=None,
        message_id=None,
        occurred_at=datetime.now(UTC),
        usage=[],
    )


async def _child_status(service, session_id: str) -> tuple[str, int, str]:
    rows = await service.turn_items(AGENT, session_id, "turn-1")
    [row] = [row for row in rows if row.item_id == "child"]
    return row.status, row.revision, row.text


async def test_a_subagent_whose_session_went_away_is_settled_unconfirmed(
    service, session_factory
) -> None:
    """A background subagent outlives its completed turn; once its session is
    gone, Switch settles it so the card stops saying it is running."""
    await _turn(service, "gone", "completed")
    await _child(service, "gone")
    await _quiet(session_factory, "gone")

    await end_orphaned_turns_once(session_factory)
    assert await _child_status(service, "gone") == (
        "failed",
        2,
        ORPHANED_SUBAGENT_TEXT,
    )
    assert (await _status_of_turn(service, "gone"))[0] == "completed"


async def test_a_subagent_of_a_live_or_moving_session_keeps_running(
    service, session_factory
) -> None:
    connection_id = await _connect(session_factory)
    async with session_factory() as db, db.begin():
        room_id = await make_room(db, member=AGENT)
        db.add(
            AgentSessionPlacement(
                agent_id=AGENT,
                session_id="placed",
                room_id=room_id,
                connection_id=connection_id,
            )
        )
    for session_id in ("placed", "recent"):
        await _turn(service, session_id, "completed")
        await _child(service, session_id)
    await _quiet(session_factory, "placed")
    await _quiet(session_factory, "recent", minutes=20)

    await end_orphaned_turns_once(session_factory)
    assert (await _child_status(service, "placed"))[0] == "in-progress"
    assert (await _child_status(service, "recent"))[0] == "in-progress"


async def _status_of_turn(service, session_id: str) -> tuple[str, int, str]:
    rows = await service.turn_items(AGENT, session_id, "turn-1")
    [row] = [row for row in rows if row.item_id == "turn"]
    return row.status, row.revision, row.text

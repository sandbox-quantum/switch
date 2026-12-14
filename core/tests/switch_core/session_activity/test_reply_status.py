# ruff: noqa: F811 -- the fixtures imported from test_publisher are parameters here.
"""A turn's status drawn on the agent's own posts."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta

import pytest
from sqlalchemy import select

from switch_core.bridges.collaboration.adapter import TurnActivity
from switch_core.db.models import Agent, BridgeMessageMap, Message
from switch_core.db.stores.message_store import MessageStore
from switch_core.session_activity import publisher as publisher_module
from switch_core.session_activity import reply_status
from switch_core.session_activity.publisher import AgentSessionActivityPublisher
from switch_core.session_activity.reply_status import (
    PICKING_UP_STEER,
    STARTING_TO_WORK,
)
from switch_core.tenant_context import current_tenant_id

from .bridge_fixtures import RecordingPlatform
from .conftest import AGENT
from .test_publisher import (
    ASKED,
    ASKED_POST,
    SESSION,
    Online,
    _open,
    _step,
    _turn,
    bridged,  # noqa: F401
    listener,  # noqa: F401
    online,  # noqa: F401
)

SHORT = timedelta(seconds=0.5)
EYES_ON = (ASKED_POST, "working", True)
EYES_OFF = (ASKED_POST, "working", False)


@dataclass
class StatusPlatform(RecordingPlatform):
    draws_status_on_posts: bool = True
    removes_finished_status: bool = True
    keeps_stopped_status: bool = True
    statuses: list[tuple[str, TurnActivity | None]] = field(default_factory=list)

    async def show_status_on_post(
        self, channel_id: str, message_ref: str, activity: TurnActivity | None
    ) -> None:
        self.statuses.append((message_ref, activity))

    def status_on(self, ref: str) -> TurnActivity | None:
        return next(
            (activity for drawn, activity in reversed(self.statuses) if drawn == ref),
            None,
        )

    def sent(self) -> list[str]:
        return [drawn.content for drawn in self.of("send_message")]


async def _never_gone(channel_id: str, error: BaseException) -> bool:
    """No channel is gone in these tests."""
    return False


@pytest.fixture
def platform() -> StatusPlatform:
    return StatusPlatform()


@pytest.fixture(autouse=True)
def short_waits(monkeypatch) -> None:
    monkeypatch.setattr(publisher_module, "GRACE", SHORT)
    monkeypatch.setattr(publisher_module, "MOVE_AFTER", SHORT)


@pytest.fixture
async def publisher(
    session_factory, bridged, listener, platform, online: Online
) -> AsyncIterator[AgentSessionActivityPublisher]:
    tenant = current_tenant_id()
    assert tenant is not None
    publisher = AgentSessionActivityPublisher(
        adapter=platform,  # type: ignore[arg-type]
        bridge_id=bridged.bridge_id,
        bridge_type="slack",
        bridge_name="Test workspace",
        tenant_id=tenant,
        listener=listener,
        session_factory=session_factory,
        agent_online=online,
        channel_gone=_never_gone,
    )
    publisher.start()
    try:
        yield publisher
    finally:
        await publisher.stop()


async def _message(
    session_factory, bridged, *, sender_client_id: str | None, post: str
) -> str:
    event_id = f"$evt-{uuid.uuid4().hex[:12]}"
    async with session_factory() as db, db.begin():
        await MessageStore().create(
            db,
            Message(
                room_id=bridged.room_id,
                transport_event_id=event_id,
                sender_id="@someone:test",
                sender_client_id=sender_client_id,
                event_type="m.room.message",
                msgtype="m.text",
                body="words",
                thread_root_event_id=ASKED,
                content={"msgtype": "m.text", "body": "words"},
            ),
            [],
        )
        db.add(
            BridgeMessageMap(
                bridge_id=bridged.bridge_id,
                external_channel_id=bridged.channel_id,
                transport_event_id=event_id,
                external_post_id=post,
            )
        )
    return event_id


async def _agent_posts(session_factory, bridged, publisher, post: str) -> None:
    async with session_factory() as db:
        client_id = await db.scalar(select(Agent.client_id).where(Agent.id == AGENT))
    await _message(session_factory, bridged, sender_client_id=client_id, post=post)
    publisher.posted_in(bridged.channel_id)


async def test_a_silent_agent_gets_a_post_carrying_the_status_and_keeps_eyes(
    service, publisher, platform, bridged
):
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: EYES_ON in platform.marks)
    assert platform.sent() == []

    await platform.wait_until(lambda: bool(platform.statuses))
    [stand_in] = platform.of("send_message")
    assert stand_in.content == STARTING_TO_WORK
    assert stand_in.thread_ref is None
    status = platform.status_on(stand_in.ref)
    assert status is not None
    assert status.turn.status == "running"
    assert status.interrupt_turn_id == "turn-1"
    assert EYES_OFF not in platform.marks
    assert platform.of("post_rich") == []


async def test_the_status_moves_down_only_once_the_agent_works_on(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    await _agent_posts(session_factory, bridged, publisher, "C:1.1")
    await platform.wait_until(lambda: platform.status_on("C:1.1") is not None)
    drawn = len(platform.statuses)

    await _agent_posts(session_factory, bridged, publisher, "C:1.2")
    await asyncio.sleep(0.2)
    assert platform.status_on("C:1.2") is None
    await platform.wait_until(lambda: platform.status_on("C:1.2") is not None)
    assert platform.statuses[drawn] == ("C:1.1", None)
    assert platform.sent() == []
    assert EYES_OFF not in platform.marks


async def test_an_ended_turn_moves_to_its_last_post_at_once_and_leaves_no_mark(
    service, publisher, platform, bridged, session_factory, monkeypatch
):
    monkeypatch.setattr(publisher_module, "MOVE_AFTER", timedelta(hours=1))
    await _turn(service, bridged.room_id, "running", 1)
    await _agent_posts(session_factory, bridged, publisher, "C:2.1")
    await platform.wait_until(lambda: platform.status_on("C:2.1") is not None)
    await _agent_posts(session_factory, bridged, publisher, "C:2.2")
    await _turn(service, bridged.room_id, "completed", 2)

    def ended() -> bool:
        status = platform.status_on("C:2.2")
        return status is not None and status.turn.status == "completed"

    await platform.wait_until(ended)
    status = platform.status_on("C:2.2")
    assert status is not None and status.interrupt_turn_id is None
    assert platform.status_on("C:2.1") is None
    assert EYES_OFF in platform.marks
    assert (ASKED_POST, "done", True) not in platform.marks
    assert publisher._live_turns == {}


async def test_a_steered_message_gets_eyes_and_a_post_if_unanswered(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    await _agent_posts(session_factory, bridged, publisher, "C:3.1")
    await platform.wait_until(lambda: platform.status_on("C:3.1") is not None)

    steer = await _message(
        session_factory, bridged, sender_client_id=None, post="C:3.2"
    )
    await _step(
        service,
        bridged.room_id,
        item_id="steer-1",
        kind="user-message",
        status="completed",
        revision=1,
        text="also do this",
        message_id=steer,
        delivery="steered",
    )
    await platform.wait_until(lambda: ("C:3.2", "working", True) in platform.marks)
    await platform.wait_until(lambda: PICKING_UP_STEER in platform.sent())
    [picked_up] = platform.of("send_message")
    await platform.wait_until(lambda: platform.status_on(picked_up.ref) is not None)
    assert ("C:3.1", None) in platform.statuses
    assert ("C:3.2", "working", False) not in platform.marks


async def test_a_question_waiting_on_an_answer_counts_as_saying_something(
    service, publisher, platform, bridged
):
    await _turn(service, bridged.room_id, "running", 1)
    await _open(service, bridged.room_id)
    await platform.wait_until(lambda: bool(platform.of("post_rich")))
    await asyncio.sleep(SHORT.total_seconds() * 3)
    assert platform.sent() == []
    assert EYES_ON in platform.marks


async def test_an_ended_turn_does_not_take_a_later_turns_post(
    service, publisher, platform, bridged, session_factory, monkeypatch
):
    monkeypatch.setattr(reply_status, "ENDED_SLACK", timedelta(0))
    await _turn(service, bridged.room_id, "running", 1)
    await _agent_posts(session_factory, bridged, publisher, "C:4.1")
    await platform.wait_until(lambda: platform.status_on("C:4.1") is not None)
    await _turn(service, bridged.room_id, "completed", 2)
    await platform.wait_until(lambda: publisher._live_turns == {})

    await _agent_posts(session_factory, bridged, publisher, "C:4.2")
    publisher._enqueue(("turn", AGENT, SESSION, "turn-1"), 0)
    await asyncio.sleep(0.3)
    assert platform.status_on("C:4.2") is None
    assert ("C:4.1", None) not in platform.statuses

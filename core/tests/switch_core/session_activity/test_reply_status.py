# ruff: noqa: F811 -- the fixtures imported from test_publisher are parameters here.
"""A turn's status drawn on the agent's own posts."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from switch_core.bridges.collaboration.adapter import (
    RichContentThrottled,
    TurnActivity,
)
from switch_core.bridges.collaboration.session.renderers.slack import status_line
from switch_core.db.models import Agent, BridgeMessageMap, Message
from switch_core.db.stores.message_store import MessageStore
from switch_core.session_activity import publisher as publisher_module
from switch_core.session_activity import reply_status
from switch_core.session_activity.publisher import AgentSessionActivityPublisher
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
    alone: list[tuple[str, str | None]] = field(default_factory=list)
    status_errors: dict[str, Exception] = field(default_factory=dict)
    status_errors_once: dict[str, Exception] = field(default_factory=dict)
    permanent_errors: set[type[Exception]] = field(default_factory=set)
    status_attempts: list[tuple[str, TurnActivity | None]] = field(default_factory=list)
    fail_remove_mark: bool = False

    def classify_refusal(self, error: BaseException) -> str:
        if any(isinstance(error, kind) for kind in self.permanent_errors):
            return "permanent"
        return super().classify_refusal(error)

    async def mark_activity(
        self,
        channel_id: str,
        message_ref: str,
        *,
        agent_name: str,
        mark: str,
        on: bool,
        force: bool = False,
    ) -> None:
        if not on and self.fail_remove_mark:
            raise RuntimeError("reactions rate limited")
        await super().mark_activity(
            channel_id,
            message_ref,
            agent_name=agent_name,
            mark=mark,
            on=on,
            force=force,
        )

    async def post_status(
        self,
        channel_id: str,
        agent_name: str,
        activity: TurnActivity,
        thread_root_id: str | None,
    ) -> str:
        ref = f"alone-{len(self.alone) + 1}"
        self.alone.append((ref, thread_root_id))
        self.statuses.append((ref, activity))
        return ref

    async def show_status_on_post(
        self, channel_id: str, message_ref: str, activity: TurnActivity | None
    ) -> None:
        self.status_attempts.append((message_ref, activity))
        once = self.status_errors_once.pop(message_ref, None)
        if once is not None:
            raise once
        error = self.status_errors.get(message_ref)
        if error is not None:
            raise error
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


async def test_a_turn_has_a_status_of_its_own_from_its_start(
    service, publisher, platform, bridged
):
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: EYES_ON in platform.marks)
    await platform.wait_until(lambda: bool(platform.alone))

    [(ref, thread_ref)] = platform.alone
    assert thread_ref is None
    status = platform.status_on(ref)
    assert status is not None
    assert status.turn.status == "running"
    assert status.interrupt_turn_id == "turn-1"
    assert platform.statuses == [(ref, status)]
    assert platform.sent() == []
    assert EYES_OFF not in platform.marks
    assert platform.of("post_rich") == []


async def test_the_agents_first_post_takes_the_status_once_it_works_on(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.alone))
    [(ref, _)] = platform.alone

    await _agent_posts(session_factory, bridged, publisher, "C:5.1")
    await asyncio.sleep(0.2)
    assert platform.status_on("C:5.1") is None
    assert (ref, None) not in platform.statuses
    await platform.wait_until(lambda: platform.status_on("C:5.1") is not None)
    assert (ref, None) in platform.statuses
    assert len(platform.alone) == 1
    assert platform.sent() == []


async def test_a_turn_answered_in_one_post_never_draws_on_the_answer(
    service, publisher, platform, bridged, session_factory, monkeypatch
):
    monkeypatch.setattr(publisher_module, "MOVE_AFTER", timedelta(hours=1))
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.alone))
    [(ref, _)] = platform.alone

    await _agent_posts(session_factory, bridged, publisher, "C:7.1")
    await _turn(service, bridged.room_id, "completed", 2)
    await platform.wait_until(lambda: (ref, None) in platform.statuses)
    await platform.wait_until(lambda: publisher._live_turns == {})
    assert all(drawn != "C:7.1" for drawn, _ in platform.statuses)


async def test_a_turn_that_ends_well_with_nothing_said_takes_its_status_down(
    service, publisher, platform, bridged
):
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.alone))
    [(ref, _)] = platform.alone

    await _turn(service, bridged.room_id, "completed", 2)
    await platform.wait_until(lambda: platform.statuses[-1] == (ref, None))
    await platform.wait_until(lambda: publisher._live_turns == {})
    assert platform.sent() == []


async def test_a_turn_with_a_subagent_still_at_work_keeps_its_status_until_it_ends(
    service, publisher, platform, bridged
):
    await _turn(service, bridged.room_id, "running", 1)
    await _step(
        service,
        bridged.room_id,
        item_id="agent-1",
        kind="tool-activity",
        status="in-progress",
        revision=1,
        title="Review the diff",
        subagent=True,
    )
    await platform.wait_until(lambda: bool(platform.alone))
    [(ref, _)] = platform.alone

    await _turn(service, bridged.room_id, "completed", 2)

    def in_background() -> bool:
        status = platform.status_on(ref)
        return status is not None and status.turn.status == "completed"

    await platform.wait_until(in_background)
    await asyncio.sleep(0.2)
    status = platform.status_on(ref)
    assert status is not None
    line = status_line(
        status.items, status.turn, elapsed_seconds=status.elapsed_seconds, awaiting=None
    )
    assert line is not None
    assert line.startswith("Sub-agent: Review the diff")
    assert (ref, None) not in platform.statuses
    assert publisher._live_turns != {}
    assert EYES_OFF not in platform.marks

    await _step(
        service,
        bridged.room_id,
        item_id="agent-1",
        kind="tool-activity",
        status="completed",
        revision=2,
        title="Review the diff",
        subagent=True,
    )
    await platform.wait_until(lambda: platform.statuses[-1] == (ref, None))
    await platform.wait_until(lambda: publisher._live_turns == {})
    await platform.wait_until(lambda: EYES_OFF in platform.marks)
    assert platform.sent() == []


async def test_a_stopped_turn_keeps_its_status(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    await _agent_posts(session_factory, bridged, publisher, "C:6.1")
    await platform.wait_until(lambda: platform.status_on("C:6.1") is not None)
    await _turn(service, bridged.room_id, "interrupted", 2)

    def stopped() -> bool:
        status = platform.status_on("C:6.1")
        return status is not None and status.turn.status == "interrupted"

    await platform.wait_until(stopped)
    assert ("C:6.1", None) not in platform.statuses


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


async def test_a_turn_that_ends_well_leaves_no_status_and_no_mark(
    service, publisher, platform, bridged, session_factory, monkeypatch
):
    await _turn(service, bridged.room_id, "running", 1)
    await _agent_posts(session_factory, bridged, publisher, "C:2.1")
    await platform.wait_until(lambda: platform.status_on("C:2.1") is not None)
    monkeypatch.setattr(publisher_module, "MOVE_AFTER", timedelta(hours=1))
    await _agent_posts(session_factory, bridged, publisher, "C:2.2")
    await _turn(service, bridged.room_id, "completed", 2)

    await platform.wait_until(lambda: EYES_OFF in platform.marks)
    await platform.wait_until(lambda: publisher._live_turns == {})
    assert platform.status_on("C:2.1") is None
    assert platform.status_on("C:2.2") is None
    assert all(
        activity is None or activity.turn.status == "running"
        for _, activity in platform.statuses
    )
    assert (ASKED_POST, "done", True) not in platform.marks


async def test_a_steered_message_gets_eyes_and_no_post(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    await _agent_posts(session_factory, bridged, publisher, "C:3.1")
    await platform.wait_until(lambda: platform.status_on("C:3.1") is not None)
    posted = len(platform.alone)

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
    await asyncio.sleep(SHORT.total_seconds() * 2)
    assert platform.sent() == []
    assert len(platform.alone) == posted
    assert ("C:3.1", None) not in platform.statuses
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
    assert platform.statuses.count(("C:4.1", None)) == 1


async def test_tick_respects_retry_backoff_after_transient_failure(
    service, publisher, platform, bridged, session_factory, monkeypatch
):
    platform.redraws_for_elapsed_time = True
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 60.0)
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.alone))

    platform.status_errors["C:8.1"] = RuntimeError("transient slack failure")
    await _agent_posts(session_factory, bridged, publisher, "C:8.1")
    await platform.wait_until(
        lambda: any(ref == "C:8.1" for ref, _ in platform.status_attempts)
    )
    attempts_before_ticks = sum(
        1 for ref, _ in platform.status_attempts if ref == "C:8.1"
    )

    future = datetime.now(UTC) + timedelta(minutes=5)
    for _ in range(5):
        publisher._tick(future)
    await asyncio.sleep(0.2)

    attempts_after_ticks = sum(
        1 for ref, _ in platform.status_attempts if ref == "C:8.1"
    )
    assert attempts_after_ticks == attempts_before_ticks


class _CantUpdateMessage(Exception):
    pass


async def test_permanent_refusal_on_post_is_not_retried_and_resumes_on_new_post(
    service, publisher, platform, bridged, session_factory
):
    platform.redraws_for_elapsed_time = True
    platform.permanent_errors.add(_CantUpdateMessage)
    platform.status_errors["C:9.1"] = _CantUpdateMessage("cant_update_message")

    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.alone))

    await _agent_posts(session_factory, bridged, publisher, "C:9.1")
    await platform.wait_until(
        lambda: any(ref == "C:9.1" for ref, _ in platform.status_attempts)
    )
    await asyncio.sleep(0.1)

    turn_key = ("turn", AGENT, SESSION, "turn-1")
    assert turn_key in publisher._live_turns
    assert publisher._drawn[turn_key].clock_due == publisher_module._NEVER

    # Neither clock ticks nor subsequent activity updates should retry C:9.1.
    future = datetime.now(UTC) + timedelta(minutes=5)
    for _ in range(5):
        publisher._tick(future)
    await _step(
        service,
        bridged.room_id,
        item_id="tool-1",
        kind="tool-activity",
        status="in-progress",
        revision=1,
        title="Still working",
    )
    await asyncio.sleep(0.3)
    assert sum(1 for ref, _ in platform.status_attempts if ref == "C:9.1") == 1

    # Posting a newer editable message resumes status drawing and completing
    # the turn still clears the working mark.
    await _agent_posts(session_factory, bridged, publisher, "C:9.2")
    await platform.wait_until(lambda: platform.status_on("C:9.2") is not None)
    await _turn(service, bridged.room_id, "completed", 2)
    await platform.wait_until(lambda: EYES_OFF in platform.marks)
    assert sum(1 for ref, _ in platform.status_attempts if ref == "C:9.1") == 1


async def test_throttled_removal_of_previous_post_is_retried(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.alone))

    await _agent_posts(session_factory, bridged, publisher, "C:10.1")
    await platform.wait_until(lambda: platform.status_on("C:10.1") is not None)

    platform.status_errors_once["C:10.1"] = RichContentThrottled(
        retry_after=0.05, text="rate limited"
    )
    await _agent_posts(session_factory, bridged, publisher, "C:10.2")
    await platform.wait_until(lambda: platform.status_on("C:10.2") is not None)
    assert ("C:10.1", None) in platform.statuses


async def test_a_status_moving_off_its_own_post_is_cleared_after_a_restart(
    service, publisher, platform, bridged, session_factory, listener, online
):
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.alone))
    [(alone, _)] = platform.alone

    platform.status_errors[alone] = RichContentThrottled(
        retry_after=60, text="rate limited"
    )
    await _agent_posts(session_factory, bridged, publisher, "C:11.1")
    await platform.wait_until(lambda: (alone, None) in platform.status_attempts)
    await publisher.stop()
    del platform.status_errors[alone]

    tenant = current_tenant_id()
    assert tenant is not None
    restarted = AgentSessionActivityPublisher(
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
    restarted.start()
    try:
        await _turn(service, bridged.room_id, "completed", 2)
        await platform.wait_until(lambda: (alone, None) in platform.statuses)
    finally:
        await restarted.stop()


async def test_a_refused_clear_of_the_previous_post_is_tried_again(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.alone))
    [(alone, _)] = platform.alone

    platform.status_errors_once[alone] = RuntimeError("internal_error")
    await _agent_posts(session_factory, bridged, publisher, "C:12.1")
    await platform.wait_until(lambda: (alone, None) in platform.status_attempts)
    await _turn(service, bridged.room_id, "completed", 2)
    await platform.wait_until(lambda: (alone, None) in platform.statuses)


async def test_publish_on_posts_preserves_backoff_set_by_marks(
    service, publisher, platform, bridged, monkeypatch
):
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 60.0)
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: EYES_ON in platform.marks)
    await platform.wait_until(lambda: bool(platform.alone))

    platform.fail_remove_mark = True
    await _turn(service, bridged.room_id, "completed", 2)
    turn_key = ("turn", AGENT, SESSION, "turn-1")
    await platform.wait_until(lambda: publisher._retries.waiting(turn_key))
    assert publisher._retries.waits[turn_key] == 120.0


async def test_a_stop_target_says_whether_the_status_can_show_the_press(
    service, publisher, platform, bridged, session_factory, monkeypatch
):
    platform.permanent_errors.add(_CantUpdateMessage)
    platform.status_errors["C:13.2"] = _CantUpdateMessage("cant_update_message")
    await _turn(service, bridged.room_id, "running", 1)
    await _agent_posts(session_factory, bridged, publisher, "C:13.1")
    await platform.wait_until(lambda: platform.status_on("C:13.1") is not None)

    target = await publisher.stop_target(bridged.channel_id, "C:13.1")
    assert target is not None
    assert target.status_can_show

    monkeypatch.setattr(platform, "rich_updates_held_for", lambda: 12.0)
    target = await publisher.stop_target(bridged.channel_id, "C:13.1")
    assert target is not None
    assert not target.status_can_show
    monkeypatch.undo()

    await _agent_posts(session_factory, bridged, publisher, "C:13.2")
    turn_key = ("turn", AGENT, SESSION, "turn-1")
    await platform.wait_until(
        lambda: "C:13.2" in publisher._drawn[turn_key].refused_posts
    )
    target = await publisher.stop_target(bridged.channel_id, "C:13.2")
    assert target is not None
    assert not target.status_can_show

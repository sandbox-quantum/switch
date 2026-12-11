from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from switch_core.attachments import ATTACHMENT_GROUP_KEY
from switch_core.bridges.collaboration.adapter import (
    ActivityMarkRefused,
    AskedQuestion,
    RemovalFailed,
    RequestCard,
    RichContentFailed,
    RichContentThrottled,
    TurnActivity,
    WorkEnding,
)
from switch_core.db.models import (
    Agent,
    AgentSessionActivityItem,
    ApprovalRequestPost,
    BridgeMessageMap,
    Client,
    ClientRoom,
    ExternalUser,
    ExternalUserClaim,
    Message,
    Room,
    SteeredMessageMark,
    TurnStatusPost,
)
from switch_core.db.stores.room_store import WORK_THREADS_ON_KEY
from switch_core.delivery.addressing import AddressingDecision
from switch_core.session_activity import publisher as publisher_module
from switch_core.session_activity.bridge_turns import status_state
from switch_core.session_activity.listener import AgentSessionActivityListener
from switch_core.session_activity.publisher import (
    AgentSessionActivityPublisher,
)
from switch_core.session_activity.service import (
    ApprovalOption,
    PlatformPerson,
    Question,
    QuestionOption,
)
from switch_core.sessions.contract import Answer, QuestionsResult
from switch_core.tenant_context import current_tenant_id

from .bridge_fixtures import (
    BridgedRoom,
    Drawn,
    RecordingPlatform,
    RefusedForGood,
    RefusedForNow,
    make_bridged_room,
    wait_until_not_none,
)
from .conftest import AGENT, make_room, pick

SESSION = "session-demo"
OPTIONS = [
    ApprovalOption("allow", "Allow", "accept"),
    ApprovalOption("deny", "Deny", "decline"),
]
ASKED = "sw_asked"
ASKED_POST = "1700000000.0001"


class Online:
    def __init__(self) -> None:
        self.value = True

    def __call__(self, _agent_id: str) -> bool:
        return self.value


@pytest.fixture
async def bridged(session_factory, people) -> BridgedRoom:
    async with session_factory() as db, db.begin():
        bridged = await make_bridged_room(db, member=AGENT)
        db.add(
            BridgeMessageMap(
                bridge_id=bridged.bridge_id,
                external_channel_id=bridged.channel_id,
                transport_event_id=ASKED,
                external_post_id=ASKED_POST,
            )
        )
    return bridged


@pytest.fixture
async def listener(postgres_url) -> AsyncIterator[AgentSessionActivityListener]:
    listener = AgentSessionActivityListener(
        lambda: create_async_engine(postgres_url, poolclass=NullPool)
    )
    await listener.start()
    await asyncio.wait_for(listener.connected.wait(), 5)
    try:
        yield listener
    finally:
        await listener.stop()


@pytest.fixture
def platform() -> RecordingPlatform:
    return RecordingPlatform()


@pytest.fixture
def online() -> Online:
    return Online()


def _publisher(session_factory, bridged, listener, platform, online):
    tenant = current_tenant_id()
    assert tenant is not None
    return AgentSessionActivityPublisher(
        adapter=platform,  # type: ignore[arg-type]
        bridge_id=bridged.bridge_id,
        bridge_type="slack",
        tenant_id=tenant,
        listener=listener,
        session_factory=session_factory,
        agent_online=online,
    )


@pytest.fixture
async def publisher(
    session_factory, bridged, listener, platform, online
) -> AsyncIterator[AgentSessionActivityPublisher]:
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    try:
        yield publisher
    finally:
        await publisher.stop()


async def _open(service, room_id, request_id="req-1", thread_id=None, **overrides):
    values = dict(
        request_id=request_id,
        turn_id="turn-1",
        kind="approval",
        title="Run `rm -rf build`?",
        detail="In the repository root.",
        options=OPTIONS,
        questions=[],
        room_id=room_id,
        thread_id=thread_id,
        expires_at=None,
    )
    values.update(overrides)
    return await service.open_approval(AGENT, SESSION, **values)


async def _card_post(session_factory, request_id="req-1") -> ApprovalRequestPost:
    async with session_factory() as db:
        return (
            await db.execute(
                select(ApprovalRequestPost).where(
                    ApprovalRequestPost.request_id == request_id
                )
            )
        ).scalar_one()


async def _turn_post(session_factory, turn_id="turn-1") -> TurnStatusPost:
    async with session_factory() as db:
        return (
            await db.execute(
                select(TurnStatusPost).where(TurnStatusPost.turn_id == turn_id)
            )
        ).scalar_one()


async def _step(
    service,
    room_id,
    *,
    item_id,
    kind,
    status,
    revision,
    turn_id="turn-1",
    title="",
    text="",
    message_id=ASKED,
    subagent=False,
    delivery=None,
):
    await service.report_item(
        AGENT,
        SESSION,
        turn_id=turn_id,
        item_id=item_id,
        kind=kind,
        revision=revision,
        status=status,
        title=title,
        text=text,
        command_id="command-1" if kind == "turn" else None,
        room_id=room_id,
        thread_id=ASKED,
        message_id=message_id,
        occurred_at=datetime.now(UTC),
        usage=[],
        subagent=subagent,
        delivery=delivery,
    )


async def _turn(service, room_id, status, revision, turn_id="turn-1"):
    await _step(
        service,
        room_id,
        item_id="turn",
        kind="turn",
        status=status,
        revision=revision,
        turn_id=turn_id,
    )


def _turns(platform: RecordingPlatform) -> list:
    return [
        drawn
        for drawn in platform.drawn
        if isinstance(drawn.content, TurnActivity) and not drawn.content.status_only
    ]


# ── Request cards ────────────────────────────────────────────────────────────


async def test_an_open_request_is_posted_and_redrawn_once_answered(
    service, publisher, platform, bridged, people, session_factory
):
    await _open(service, bridged.room_id)
    [posted] = await platform.wait_for(1)
    assert posted.call == "post_rich"
    assert posted.channel_id == bridged.channel_id
    request = posted.content.request
    assert request.state == "open"
    assert request.content.detail == "In the repository root."
    assert posted.content.reference.handle == "A1"
    assert [o.decision for o in request.content.options] == ["accept", "decline"]
    post = await _card_post(session_factory)
    assert post.external_post_id == posted.ref
    assert post.token == posted.content.reference.token

    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("allow"),
        answerer=PlatformPerson(people.owner),
    )
    _, redrawn = await platform.wait_for(2)
    assert redrawn.call == "update_rich"
    assert redrawn.ref == posted.ref
    request = redrawn.content.request
    assert request.state == "resolved"
    assert request.result.result.option_id == "allow"
    assert request.decided_by.surface == "slack"


async def test_a_questions_card_is_drawn_and_shows_its_answers(
    service, publisher, platform, bridged, people
):
    await _open(
        service,
        bridged.room_id,
        kind="questions",
        detail=None,
        options=[],
        questions=[
            Question(
                id="q-env",
                title="Environment",
                prompt="Where should it go?",
                options=[
                    QuestionOption("staging", "Staging", None),
                    QuestionOption("prod", "Production", "Live traffic"),
                ],
                multi_select=False,
                allow_custom_answer=True,
            )
        ],
    )
    [posted] = await platform.wait_for(1)
    content = posted.content.request.content
    assert content.kind == "questions"
    assert [o.option_id for o in content.questions[0].options] == ["staging", "prod"]

    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=QuestionsResult(
            kind="questions",
            answers=[
                Answer(
                    question_id="q-env", selected_option_ids=[], custom_text="canary"
                )
            ],
        ),
        answerer=PlatformPerson(people.owner),
    )
    _, redrawn = await platform.wait_for(2)
    result = redrawn.content.request.result.result
    assert result.kind == "questions"
    assert result.answers[0].custom_text == "canary"


async def test_a_request_outside_the_bridge_is_not_posted(
    service, publisher, platform, session_factory
):
    async with session_factory() as db, db.begin():
        elsewhere = await make_room(db, member=AGENT)
    await _open(service, elsewhere)
    await _open(service, None, request_id="req-2")
    await asyncio.sleep(0.5)
    assert platform.drawn == []


async def test_a_card_goes_into_the_thread_it_answers(
    service, publisher, platform, bridged, session_factory
):
    await _open(service, bridged.room_id, thread_id=ASKED)
    [posted] = await platform.wait_for(1)
    assert posted.thread_ref == ASKED_POST
    assert (await _card_post(session_factory)).thread_ref == ASKED_POST


@pytest.mark.parametrize(
    ("message_id", "at_root"), [(ASKED, True), ("sw_reply", False)]
)
async def test_a_card_says_whether_its_turn_was_asked_at_the_channel_root(
    service, publisher, platform, bridged, message_id, at_root
):
    """An adapter that can also show a thread reply in the channel keeps the
    card in the thread and asks for that, for a question threaded under a
    channel-root message only."""
    platform.broadcasts_thread_replies = True
    await _step(
        service,
        bridged.room_id,
        item_id="turn",
        kind="turn",
        status="running",
        revision=1,
        message_id=message_id,
    )
    await _open(service, bridged.room_id, thread_id=ASKED)
    await platform.wait_until(
        lambda: any(isinstance(d.content, RequestCard) for d in platform.drawn)
    )
    [card] = [d for d in platform.drawn if isinstance(d.content, RequestCard)]
    assert card.thread_ref == ASKED_POST
    assert card.content.asked_at_root is at_root


async def test_a_root_asked_card_goes_to_the_channel_when_a_thread_is_not_shown(
    service, publisher, platform, bridged, session_factory
):
    """Where the platform cannot mirror a thread reply into its channel, a
    card in that thread is a question nobody opening the channel sees, and
    only that thread could answer it. It is asked at the root instead."""
    await _step(
        service,
        bridged.room_id,
        item_id="turn",
        kind="turn",
        status="running",
        revision=1,
        message_id=ASKED,
    )
    await _open(service, bridged.room_id, thread_id=ASKED)
    await platform.wait_until(
        lambda: any(isinstance(d.content, RequestCard) for d in platform.drawn)
    )
    [card] = [d for d in platform.drawn if isinstance(d.content, RequestCard)]
    assert card.thread_ref is None
    assert (await _card_post(session_factory)).thread_ref is None


async def test_a_card_asked_inside_a_thread_stays_there_without_broadcast(
    service, publisher, platform, bridged, session_factory
):
    """Moving that one to the root would put it in front of a channel that
    was never part of the conversation."""
    await _step(
        service,
        bridged.room_id,
        item_id="turn",
        kind="turn",
        status="running",
        revision=1,
        message_id="sw_reply",
    )
    await _open(service, bridged.room_id, thread_id=ASKED)
    await platform.wait_until(
        lambda: any(isinstance(d.content, RequestCard) for d in platform.drawn)
    )
    [card] = [d for d in platform.drawn if isinstance(d.content, RequestCard)]
    assert card.thread_ref == ASKED_POST
    assert (await _card_post(session_factory)).thread_ref == ASKED_POST


async def test_a_card_whose_turn_is_not_recorded_stays_in_its_thread(
    service, publisher, platform, bridged
):
    """An unrecorded turn may have been a thread conversation the channel was
    never part of, so its card is not also shown in the channel."""
    await _open(service, bridged.room_id, thread_id=ASKED)
    await platform.wait_until(
        lambda: any(isinstance(d.content, RequestCard) for d in platform.drawn)
    )
    [card] = [d for d in platform.drawn if isinstance(d.content, RequestCard)]
    assert card.content.asked_at_root is False


async def test_a_card_in_a_thread_names_the_owner_who_may_answer_it(
    service, publisher, platform, bridged, session_factory
):
    """Slack's thread following reaches only the people already in the thread,
    and the owner who has to answer is often not one of them."""
    suffix = uuid.uuid4().hex[:8]
    async with session_factory() as db, db.begin():
        owner_id = await db.scalar(select(Agent.owner_id).where(Agent.id == AGENT))
        client = Client(
            transport_user_id=f"@owner-{suffix}:test", display_name="owner", type="user"
        )
        db.add(client)
        await db.flush()
        account = ExternalUser(
            bridge_id=bridged.bridge_id,
            external_user_id=f"U{suffix.upper()}",
            external_username=f"owner-{suffix}",
            client_id=client.id,
        )
        db.add_all([account, ClientRoom(client_id=client.id, room_id=bridged.room_id)])
        await db.flush()
        db.add(ExternalUserClaim(external_user_id=account.id, user_id=owner_id))

    await _open(service, bridged.room_id, thread_id=ASKED)
    [posted] = await platform.wait_for(1)
    assert posted.thread_ref == ASKED_POST
    assert posted.content.notify_external_id == f"U{suffix.upper()}"


def _bare_publisher() -> AgentSessionActivityPublisher:
    return AgentSessionActivityPublisher(
        adapter=RecordingPlatform(),  # type: ignore[arg-type]
        bridge_id="bridge",
        bridge_type="slack",
        tenant_id="tenant",
        listener=MagicMock(),
        session_factory=MagicMock(),
        agent_online=Online(),
    )


async def test_a_card_at_the_channel_root_names_whoever_asked_as_before(monkeypatch):
    publisher = _bare_publisher()
    asked = AsyncMock(return_value="UASKER")
    answerer = AsyncMock()
    monkeypatch.setattr(publisher_module, "notification_recipient", asked)
    monkeypatch.setattr(publisher_module, "request_card_recipient", answerer)
    agent = SimpleNamespace(name="agent", owner_id="owner")

    assert (
        await publisher._card_recipient(AsyncMock(), "room", agent, None, None)  # type: ignore[arg-type]
        == "UASKER"
    )
    assert asked.call_args.kwargs["thread_id"] is None
    assert asked.call_args.kwargs["surface"] == "slack"
    answerer.assert_not_called()


async def test_a_card_in_a_thread_asks_the_addressing_policy_who_may_answer(
    monkeypatch,
):
    publisher = _bare_publisher()
    asked = AsyncMock()
    answerer = AsyncMock(return_value="UOWNER")
    permitted = AsyncMock(return_value=AddressingDecision(allowed=False, refusal="no"))
    monkeypatch.setattr(publisher_module, "notification_recipient", asked)
    monkeypatch.setattr(publisher_module, "request_card_recipient", answerer)
    monkeypatch.setattr(publisher._addressing, "permitted", permitted)
    agent = SimpleNamespace(name="agent", owner_id="owner")
    db = AsyncMock()

    assert (
        await publisher._card_recipient(db, "room", agent, None, "123.456")  # type: ignore[arg-type]
        == "UOWNER"
    )
    asked.assert_not_called()
    kwargs = answerer.call_args.kwargs
    assert (kwargs["bridge_id"], kwargs["room_id"]) == ("bridge", "room")
    assert await kwargs["may_answer"]("@someone:switch") is False
    permitted.assert_awaited_once_with(
        db, agent=agent, room_id="room", sender="@someone:switch"
    )


async def test_a_refused_post_releases_its_handle(
    service, publisher, platform, bridged, session_factory
):
    platform.refuse_posts = True
    await _open(service, bridged.room_id)
    await asyncio.sleep(0.5)
    async with session_factory() as db:
        assert (await db.execute(select(ApprovalRequestPost))).first() is None


async def test_a_card_refused_for_good_is_posted_once_and_dropped(
    service, publisher, platform, bridged, monkeypatch
):
    """A post too large for the platform used to be retried for as long as
    the process ran."""
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform.post_error = RefusedForGood("Content too large", text="")
    await _open(service, bridged.room_id)
    await platform.wait_until(lambda: platform.post_attempts >= 1)
    await asyncio.sleep(0.5)

    assert platform.post_attempts == 1
    assert publisher._retries.waits == {}


async def test_a_card_refused_a_bounded_number_of_times_is_then_dropped(
    service, publisher, platform, bridged, monkeypatch, caplog
):
    """A 403 for a bot not yet in the channel can clear, so it gets a few
    attempts; one that never clears stops being sent."""
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform.post_error = RefusedForNow("forbidden", text="")
    await _open(service, bridged.room_id)
    await platform.wait_until(
        lambda: platform.post_attempts >= publisher_module._MAX_REFUSALS
    )
    await asyncio.sleep(1.0)

    assert platform.post_attempts == publisher_module._MAX_REFUSALS
    assert publisher._retries.waits == {}
    assert publisher._retries.refusals == {}
    assert "refused it 5 times in a row; dropping it: forbidden" in caplog.text


async def test_a_card_whose_bounded_refusal_clears_is_posted(
    service, publisher, platform, bridged, monkeypatch
):
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform.post_error = RefusedForNow("forbidden", text="")
    await _open(service, bridged.room_id)
    await platform.wait_until(lambda: platform.post_attempts >= 2)

    platform.post_error = None
    [posted] = await platform.wait_for(1)
    assert posted.call == "post_rich"
    assert publisher._retries.refusals == {}


async def test_a_card_failing_transiently_is_tried_past_the_refusal_cap(
    service, publisher, platform, bridged, monkeypatch
):
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    monkeypatch.setattr(publisher_module, "_RETRY_MAX_SECONDS", 0.1)
    platform.post_error = RichContentFailed("refused", text="")
    await _open(service, bridged.room_id)
    await platform.wait_until(
        lambda: platform.post_attempts > publisher_module._MAX_REFUSALS + 1
    )

    platform.post_error = None
    [posted] = await platform.wait_for(1)
    assert posted.call == "post_rich"


async def test_open_requests_are_posted_on_start(
    service, session_factory, bridged, listener, platform, online
):
    await _open(service, bridged.room_id)
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    try:
        [posted] = await platform.wait_for(1)
        assert posted.call == "post_rich"
    finally:
        await publisher.stop()


async def test_an_answered_card_is_taken_off_a_platform_that_removes_them(
    service, publisher, platform, bridged, people, session_factory
):
    platform.removes_answered_cards = True
    await _open(service, bridged.room_id)
    [posted] = await platform.wait_for(1)
    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("deny"),
        answerer=PlatformPerson(people.owner),
    )
    await platform.wait_until(lambda: bool(platform.of("remove_publication")))
    [removed] = platform.of("remove_publication")
    assert removed.ref == posted.ref
    assert platform.of("update_rich") == []
    assert (await _card_post(session_factory)).removed_at is not None


async def test_an_unconfirmed_card_is_disclosed_once_where_it_cannot_be_found(
    service, session_factory, bridged, listener, platform, online
):
    platform.recovers_uncertain_posts = False
    platform.discloses_unconfirmed_posts = True
    await _open(service, bridged.room_id)
    async with session_factory() as db, db.begin():
        db.add(
            ApprovalRequestPost(
                bridge_id=bridged.bridge_id,
                agent_id=AGENT,
                session_id=SESSION,
                request_id="req-1",
                token="tok-lost",
                handle="A1",
                external_channel_id=bridged.channel_id,
                external_post_id=None,
            )
        )
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    try:
        [notice] = await platform.wait_for(1)
        assert notice.call == "admin_message"
        assert "**A1**" in notice.content
        assert "answer it in Switch Console instead" in notice.content
        assert "switchdash://" not in notice.content
        assert (await _card_post(session_factory)).unconfirmed_notice_at is not None
        await service.close_approval(AGENT, SESSION, "req-1")
        await asyncio.sleep(0.5)
        assert len(platform.drawn) == 1
    finally:
        await publisher.stop()


async def test_a_card_says_the_host_is_offline(
    service, publisher, platform, bridged, online
):
    online.value = False
    await _open(service, bridged.room_id)
    [posted] = await platform.wait_for(1)
    assert isinstance(posted.content, RequestCard)
    assert "offline" in (posted.content.unavailable_reason or "")


# ── Turns ────────────────────────────────────────────────────────────────────


async def test_a_turn_is_drawn_step_by_step_in_one_message(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    [first] = await platform.wait_for(1)
    assert first.call == "post_rich"
    assert first.thread_ref == ASKED_POST
    assert first.content.turn.status == "running"
    assert first.content.interrupt_turn_id == "turn-1"

    await _step(
        service,
        bridged.room_id,
        item_id="tool-1",
        kind="tool-activity",
        status="in-progress",
        revision=1,
        title="Ran `pytest`",
    )
    await platform.wait_until(lambda: len(_turns(platform)) == 2)
    second = _turns(platform)[1]
    assert (second.call, second.ref) == ("update_rich", first.ref)
    assert [(i.item_id, i.status) for i in second.content.items] == [
        ("tool-1", "in-progress")
    ]

    await _step(
        service,
        bridged.room_id,
        item_id="said-1",
        kind="assistant-message",
        status="in-progress",
        revision=1,
        text="Looking at the failures",
    )
    await asyncio.sleep(0.5)
    assert len(_turns(platform)) == 2, "prose alone does not redraw the message"

    await _step(
        service,
        bridged.room_id,
        item_id="tool-1",
        kind="tool-activity",
        status="completed",
        revision=2,
        title="Ran `pytest`",
    )
    await _turn(service, bridged.room_id, "completed", 5)
    await platform.wait_until(
        lambda: _turns(platform)[-1].content.turn.status == "completed"
    )
    last = _turns(platform)[-1]
    assert last.ref == first.ref
    assert last.content.interrupt_turn_id is None
    assert [i.item_id for i in last.content.items] == ["tool-1", "said-1"]
    assert last.content.items[1].text == "Looking at the failures"
    assert last.content.elapsed_seconds is not None
    post = await _turn_post(session_factory)
    assert post.external_post_id == first.ref


async def test_the_asking_message_is_marked_working_while_the_turn_runs(
    service, publisher, platform, bridged, session_factory
):
    # Queued with nothing ahead of it, the turn is about to start: no queued
    # mark flashes on the message first.
    await _turn(service, bridged.room_id, "queued", 1)
    await platform.wait_until(lambda: platform.marks == [(ASKED_POST, "working", True)])
    post = await _turn_post(session_factory)
    assert (post.reaction_message_ref, post.mark) == (ASKED_POST, "working")

    await _turn(service, bridged.room_id, "running", 2)
    await asyncio.sleep(0.3)
    assert platform.marks == [(ASKED_POST, "working", True)]

    await _turn(service, bridged.room_id, "completed", 3)
    await platform.wait_until(lambda: len(platform.marks) == 2)
    assert platform.marks[-1] == (ASKED_POST, "working", False)
    assert (await _turn_post(session_factory)).mark is None


STEERED = "sw_correction"
STEERED_POST = "1700000000.0002"


async def _steer(service, session_factory, bridged, *, mapped: bool = True) -> None:
    """A correction steered into turn-1 while it runs, posted on the platform."""
    if mapped:
        async with session_factory() as db, db.begin():
            db.add(
                BridgeMessageMap(
                    bridge_id=bridged.bridge_id,
                    external_channel_id=bridged.channel_id,
                    transport_event_id=STEERED,
                    external_post_id=STEERED_POST,
                )
            )
    await _step(
        service,
        bridged.room_id,
        item_id=f"user-{STEERED}",
        kind="user-message",
        status="completed",
        revision=1,
        text="No, use the other file",
        message_id=STEERED,
        delivery="steered",
    )


async def test_a_steered_message_is_marked_working_until_its_turn_ends(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: platform.marks == [(ASKED_POST, "working", True)])

    await _steer(service, session_factory, bridged)
    await platform.wait_until(lambda: (STEERED_POST, "working", True) in platform.marks)

    await _turn(service, bridged.room_id, "completed", 3)
    await platform.wait_until(
        lambda: (
            (STEERED_POST, "working", False) in platform.marks
            and (ASKED_POST, "working", False) in platform.marks
        )
    )
    assert platform.marks.count((STEERED_POST, "working", True)) == 1
    async with session_factory() as db:
        marks = list(await db.scalars(select(SteeredMessageMark)))
    assert [(mark.message_id, mark.marked) for mark in marks] == [(STEERED, False)]


async def test_a_steered_message_not_yet_on_the_platform_is_marked_once_it_is(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    await _steer(service, session_factory, bridged, mapped=False)
    await platform.wait_until(lambda: len(platform.marks) == 1)
    await asyncio.sleep(0.3)
    assert all(ref != STEERED_POST for ref, _, _ in platform.marks)

    async with session_factory() as db, db.begin():
        db.add(
            BridgeMessageMap(
                bridge_id=bridged.bridge_id,
                external_channel_id=bridged.channel_id,
                transport_event_id=STEERED,
                external_post_id=STEERED_POST,
            )
        )
    # The turn's next change tries again.
    await _turn(service, bridged.room_id, "running", 2)
    await platform.wait_until(lambda: (STEERED_POST, "working", True) in platform.marks)


async def test_a_steered_marker_is_taken_off_again_after_a_failed_try(
    service, publisher, platform, bridged, session_factory, monkeypatch
):
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    await _turn(service, bridged.room_id, "running", 1)
    await _steer(service, session_factory, bridged)
    await platform.wait_until(lambda: (STEERED_POST, "working", True) in platform.marks)
    real = platform.mark_activity
    failed = False

    async def flaky(channel, ref, *, agent_name, mark, on, force):
        nonlocal failed
        if ref == STEERED_POST and not on and not failed:
            failed = True
            raise RuntimeError("platform timed out")
        await real(channel, ref, agent_name=agent_name, mark=mark, on=on, force=force)

    platform.mark_activity = flaky  # type: ignore[method-assign]
    await _turn(service, bridged.room_id, "completed", 3)
    await platform.wait_until(
        lambda: (STEERED_POST, "working", False) in platform.marks
    )
    assert failed


async def test_a_marker_two_turns_share_comes_off_with_the_last(
    service, publisher, platform, bridged
):
    await _turn(service, bridged.room_id, "running", 1, turn_id="turn-1")
    await _turn(service, bridged.room_id, "running", 1, turn_id="turn-2")
    await platform.wait_until(lambda: len(platform.marks) == 2)
    await _turn(service, bridged.room_id, "completed", 2, turn_id="turn-1")
    await asyncio.sleep(0.5)
    assert all(on for _, _, on in platform.marks)
    await _turn(service, bridged.room_id, "completed", 2, turn_id="turn-2")
    await platform.wait_until(lambda: platform.marks[-1][2] is False)
    assert [on for _, _, on in platform.marks].count(False) == 1


async def test_a_stuck_turn_gets_a_message_of_its_own_until_it_clears(
    service, publisher, platform, bridged, online, session_factory
):
    online.value = False
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(
        lambda: any(
            isinstance(d.content, TurnActivity) and d.content.status_only
            for d in platform.drawn
        )
    )
    [attention] = [
        d
        for d in platform.drawn
        if isinstance(d.content, TurnActivity) and d.content.status_only
    ]
    assert attention.call == "post_rich"
    assert "offline" in attention.content.error_summary
    assert (await _turn_post(session_factory)).attention_post_id == attention.ref

    online.value = True
    await _turn(service, bridged.room_id, "completed", 2)
    await platform.wait_until(
        lambda: (
            platform.drawn[-1].call == "update_rich"
            and platform.drawn[-1].ref == attention.ref
        )
    )
    assert platform.drawn[-1].content.error_summary is None


async def test_a_cleared_attention_post_is_taken_down_where_the_platform_says_so(
    service, publisher, platform, bridged, online, session_factory
):
    """Redrawn into the turn's plain state it would be a second status line;
    a problem that comes back gets a post of its own that notifies again."""
    platform.removes_cleared_attention = True
    online.value = False
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(
        lambda: any(
            isinstance(d.content, TurnActivity) and d.content.status_only
            for d in platform.drawn
        )
    )
    [attention] = [
        d
        for d in platform.drawn
        if isinstance(d.content, TurnActivity) and d.content.status_only
    ]

    online.value = True
    await _turn(service, bridged.room_id, "completed", 2)
    await platform.wait_until(lambda: platform.drawn[-1].call == "remove_publication")
    assert platform.drawn[-1].ref == attention.ref
    assert (await _turn_post(session_factory)).attention_post_id is None
    assert not any(
        d.call == "update_rich" and d.ref == attention.ref for d in platform.drawn
    )


@pytest.mark.parametrize(
    ("message_id", "thread_ref"), [(ASKED, None), ("sw_reply", ASKED_POST)]
)
async def test_a_turn_asked_in_the_channel_stays_beside_its_message(
    service, publisher, platform, bridged, message_id, thread_ref
):
    """Where a thread under the message would be a conversation of its own,
    a turn asked in the channel is drawn in the channel. One asked inside a
    thread stays in that thread."""
    platform.threads_answers_to_root_messages = False
    await _step(
        service,
        bridged.room_id,
        item_id="turn",
        kind="turn",
        status="running",
        revision=1,
        message_id=message_id,
    )
    await platform.wait_until(lambda: len(_turns(platform)) == 1)
    assert _turns(platform)[0].thread_ref == thread_ref
    assert platform.marks[0][1:] == ("working", True)


async def test_a_turn_waiting_on_a_request_says_so_until_it_settles(
    service, publisher, platform, bridged
):
    """The host keeps the call it wants permission for marked in progress, so
    the status has to be told the turn is held up rather than running it."""
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: len(_turns(platform)) == 1)
    assert _turns(platform)[0].content.awaiting is None

    await _open(service, bridged.room_id, thread_id=ASKED)
    await platform.wait_until(
        lambda: _turns(platform)[-1].content.awaiting == "approval"
    )

    await service.close_approval(AGENT, SESSION, "req-1")
    await platform.wait_until(lambda: _turns(platform)[-1].content.awaiting is None)


@pytest.mark.parametrize(
    ("status", "mark", "keeps_stopped"),
    [
        ("completed", "done", False),
        ("completed", "done", True),
        ("interrupted", "stopped", False),
    ],
)
async def test_a_finished_status_comes_down_and_the_question_says_how_it_ended(
    service, publisher, platform, bridged, session_factory, status, mark, keeps_stopped
):
    """Where the status is a line in the conversation, a finished one is only
    in the way: it comes down, and the asking message carries the ending."""
    platform.removes_finished_status = True
    platform.keeps_stopped_status = keeps_stopped
    await _turn(service, bridged.room_id, "running", 1)
    [first] = await platform.wait_for(1)

    await _turn(service, bridged.room_id, status, 2)
    await platform.wait_until(lambda: (ASKED_POST, mark, True) in platform.marks)
    removals = [d for d in platform.drawn if d.call == "remove_publication"]
    assert [d.ref for d in removals] == [first.ref]
    assert platform.marks[-2:] == [
        (ASKED_POST, "working", False),
        (ASKED_POST, mark, True),
    ]
    assert (await _turn_post(session_factory)).removed_at is not None

    # Nothing draws into the message again, whatever the turn reports later.
    await _turn(service, bridged.room_id, status, 3)
    await asyncio.sleep(0.3)
    assert not any(
        d.call == "update_rich" and d.ref == first.ref for d in platform.drawn
    )


async def test_a_failed_turn_keeps_its_status(service, publisher, platform, bridged):
    platform.removes_finished_status = True
    await _turn(service, bridged.room_id, "running", 1)
    [first] = await platform.wait_for(1)

    await _turn(service, bridged.room_id, "error", 2)
    await platform.wait_until(
        lambda: _turns(platform)[-1].content.turn.status == "error"
    )
    assert _turns(platform)[-1].ref == first.ref
    assert not any(d.call == "remove_publication" for d in platform.drawn)
    assert not any(m[1] in ("done", "stopped") for m in platform.marks)


async def test_a_stopped_turn_keeps_its_status_where_the_platform_says_so(
    service, publisher, platform, bridged
):
    """Where only the routine summary comes down (Slack), a stopped turn is
    kept like a failed one: its status says it did not finish, so there is no
    mark saying so as well."""
    platform.removes_finished_status = True
    platform.keeps_stopped_status = True
    await _turn(service, bridged.room_id, "running", 1)
    [first] = await platform.wait_for(1)

    await _turn(service, bridged.room_id, "interrupted", 2)
    await platform.wait_until(
        lambda: _turns(platform)[-1].content.turn.status == "interrupted"
    )
    await platform.wait_until(lambda: (ASKED_POST, "working", False) in platform.marks)
    assert _turns(platform)[-1].ref == first.ref
    assert not any(d.call == "remove_publication" for d in platform.drawn)
    assert not any(m[1] in ("done", "stopped") for m in platform.marks)


async def test_a_turn_first_seen_finished_gets_no_status_only_its_mark(
    service, publisher, platform, bridged
):
    """Where finished statuses come down, a turn that is already over when
    the publisher first sees it is not posted just to be taken down."""
    platform.removes_finished_status = True
    await _turn(service, bridged.room_id, "completed", 1)

    await platform.wait_until(lambda: (ASKED_POST, "done", True) in platform.marks)
    assert _turns(platform) == []


async def test_the_activity_is_found_from_the_asking_message(
    service, publisher, platform, bridged
):
    """Once the status has come down, or where it never went up, the message
    that asked is the way into the turn."""
    await _turn(service, bridged.room_id, "running", 1)
    await _step(
        service,
        bridged.room_id,
        item_id="tool-1",
        kind="tool-activity",
        status="completed",
        revision=1,
        title="ls",
    )
    await platform.wait_for(1)

    snapshot = await publisher.activity_shown_at(bridged.channel_id, ASKED_POST)

    assert snapshot is not None
    assert [item.title for item in snapshot.items] == ["ls"]
    assert await publisher.activity_shown_at(bridged.channel_id, "elsewhere") is None


def test_the_clock_stops_earning_redraws_where_the_platform_says_so():
    """Discord limits edits to older messages, so past its horizon a running
    turn is redrawn only when it changes."""
    view = SimpleNamespace(turn=SimpleNamespace(status="running"), items=[])
    state = partial(
        status_state,
        interrupt_turn_id=None,
        clock_redraws=True,
        clock_seconds=10.0,
        clock_until=3600.0,
        closed_by_platform=False,
        awaiting=None,
    )

    assert state(view, elapsed_seconds=12) != state(view, elapsed_seconds=22)
    assert state(view, elapsed_seconds=3599) != state(view, elapsed_seconds=3601)
    assert state(view, elapsed_seconds=3601) == state(view, elapsed_seconds=7000)


@pytest.mark.parametrize("restart", [False, True])
async def test_a_subagent_that_outlives_its_turn_redraws_the_turn_when_it_ends(
    service, session_factory, bridged, listener, platform, online, restart
):
    """A background subagent goes on after the turn that started it, and its
    host closes its call only when the subagent itself ends. The turn's message
    has to move then too, or it says "running" over a subagent long finished;
    and it has to even when Switch restarted in between, so a publisher that
    never drew the turn still edits the message it has.

    Adapted from atharvgaur1845's test in #1714, with the restart run from
    himanshu748's in #1546."""
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    try:
        await _turn(service, bridged.room_id, "running", 1)
        await platform.wait_for(1)
        await _step(
            service,
            bridged.room_id,
            item_id="agent-1",
            kind="tool-activity",
            status="in-progress",
            revision=1,
            title="Find the retry setting",
            subagent=True,
        )
        await _turn(service, bridged.room_id, "completed", 3)
        await platform.wait_until(
            lambda: _turns(platform)[-1].content.turn.status == "completed"
        )
        ended = len(_turns(platform))
        assert [(i.subagent, i.status) for i in _turns(platform)[-1].content.items] == [
            (True, "in-progress")
        ]
        if restart:
            await publisher.stop()
            publisher = _publisher(session_factory, bridged, listener, platform, online)
            publisher.start()

        await _step(
            service,
            bridged.room_id,
            item_id="agent-1",
            kind="tool-activity",
            status="completed",
            revision=4,
            title="Find the retry setting",
            subagent=True,
        )
        await platform.wait_until(lambda: len(_turns(platform)) > ended)
        last = _turns(platform)[-1]
        assert last.call == "update_rich"
        assert [(i.subagent, i.status) for i in last.content.items] == [
            (True, "completed")
        ]
        assert (await _turn_post(session_factory)).external_post_id == last.ref
    finally:
        await publisher.stop()


async def test_a_turn_that_failed_says_so(service, publisher, platform, bridged):
    await _turn(service, bridged.room_id, "error", 1)
    await platform.wait_until(
        lambda: any(
            isinstance(d.content, TurnActivity) and d.content.error_summary
            for d in platform.drawn
        )
    )


async def test_a_queued_turns_stop_control_follows_the_running_turn(
    service, publisher, platform, bridged
):
    await _turn(service, bridged.room_id, "running", 1, turn_id="turn-1")
    await _turn(service, bridged.room_id, "queued", 1, turn_id="turn-2")
    await platform.wait_until(lambda: len(_turns(platform)) >= 2)

    def queued_names():
        return [
            d.content.interrupt_turn_id
            for d in _turns(platform)
            if d.content.turn.turn_id == "turn-2"
        ]

    assert queued_names()[-1] == "turn-1"
    await _turn(service, bridged.room_id, "completed", 2, turn_id="turn-1")
    await _turn(service, bridged.room_id, "running", 2, turn_id="turn-2")
    await platform.wait_until(lambda: queued_names()[-1] == "turn-2")


async def test_a_press_on_a_turns_message_finds_its_turn(
    service, publisher, platform, bridged
):
    await _turn(service, bridged.room_id, "running", 1)
    [posted] = await platform.wait_for(1)
    # The row `stop_target` looks up is written just after the message that
    # shows it, not with it (`_begin_turn`), so a slow machine may still be
    # catching up to it the instant after `wait_for` sees the message itself.
    target = await wait_until_not_none(
        lambda: publisher.stop_target(bridged.channel_id, posted.ref)
    )
    assert target is not None
    assert (target.agent_id, target.session_id, target.room_id) == (
        AGENT,
        SESSION,
        bridged.room_id,
    )
    assert target.running_turn_id == "turn-1"
    shown = await publisher.activity_shown_at(bridged.channel_id, posted.ref)
    assert shown is not None and shown.turn.turn_id == "turn-1"
    assert await publisher.stop_target(bridged.channel_id, "elsewhere") is None
    assert await publisher.stop_target("another-channel", posted.ref) is None


async def test_a_restart_redraws_running_turns_but_not_ones_already_shown_ended(
    service, session_factory, bridged, listener, online
):
    platform = RecordingPlatform()
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    try:
        await _turn(service, bridged.room_id, "running", 1, turn_id="turn-1")
        await _turn(service, bridged.room_id, "running", 1, turn_id="turn-2")
        # Turns, not draws: turn-1 drawn before turn-2 started is redrawn to
        # name turn-2 in its stop control, a third draw that can land in the
        # same poll as the second.
        await platform.wait_until(
            lambda: (
                {d.content.turn.turn_id for d in _turns(platform)}
                == {"turn-1", "turn-2"}
            )
        )
        await _turn(service, bridged.room_id, "completed", 2, turn_id="turn-1")
        await platform.wait_until(
            lambda: any(d.content.turn.status == "completed" for d in _turns(platform))
        )
    finally:
        await publisher.stop()

    restarted = RecordingPlatform()
    publisher = _publisher(session_factory, bridged, listener, restarted, online)
    publisher.start()
    try:
        await restarted.wait_until(lambda: len(_turns(restarted)) >= 1)
        await asyncio.sleep(0.3)
        assert [(d.call, d.content.turn.turn_id) for d in _turns(restarted)] == [
            ("update_rich", "turn-2")
        ]
    finally:
        await publisher.stop()


# ── Under a rate limit ───────────────────────────────────────────────────────


def _key(turn_id: str) -> tuple[str, ...]:
    return ("turn", AGENT, SESSION, turn_id)


async def test_the_asking_message_is_marked_before_its_card_can_be_posted(
    service, publisher, platform, bridged, session_factory
):
    """The 👀 says the agent has the message, so it goes on as the turn starts
    rather than once the platform has room for the card."""
    platform.turn_post_errors["turn-1"] = RichContentThrottled(retry_after=0.2, text="")
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: platform.marks == [(ASKED_POST, "working", True)])
    assert _turns(platform) == []

    del platform.turn_post_errors["turn-1"]
    await platform.wait_until(lambda: len(_turns(platform)) == 1)
    assert platform.marks == [(ASKED_POST, "working", True)]
    assert (await _turn_post(session_factory)).mark == "working"


async def test_a_turn_that_ends_before_its_card_posts_takes_its_mark_off(
    service, publisher, platform, bridged
):
    platform.turn_post_errors["turn-1"] = RichContentFailed("refused", text="")
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: platform.marks == [(ASKED_POST, "working", True)])

    await _turn(service, bridged.room_id, "completed", 2)
    await platform.wait_until(lambda: len(platform.marks) == 2)
    assert platform.marks[-1] == (ASKED_POST, "working", False)


async def test_a_mark_put_on_before_its_card_is_not_taken_off_by_another_turn(
    service, publisher, platform, bridged
):
    """Every agent shares one 👀 here, and a turn whose card has not posted yet
    still holds it."""
    await _turn(service, bridged.room_id, "running", 1, turn_id="turn-1")
    await platform.wait_until(lambda: len(platform.marks) == 1)
    platform.turn_post_errors["turn-2"] = RichContentThrottled(retry_after=0.2, text="")
    await _turn(service, bridged.room_id, "running", 1, turn_id="turn-2")
    await platform.wait_until(lambda: len(platform.marks) == 2)

    await _turn(service, bridged.room_id, "completed", 2, turn_id="turn-1")
    await asyncio.sleep(0.5)
    assert all(on for _, _, on in platform.marks)


async def test_a_card_opened_but_not_yet_drawn_is_drawn_into_rather_than_posted_again(
    service, publisher, platform, bridged, session_factory
):
    platform.open_undrawn.add("turn-1")
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: len(_turns(platform)) == 1)

    [opened] = platform.of("opened")
    [drawn] = _turns(platform)
    assert (drawn.call, drawn.ref) == ("update_rich", opened.ref)
    assert platform.of("post_rich") == []
    assert (await _turn_post(session_factory)).external_post_id == opened.ref


async def test_a_card_opened_but_not_drawn_into_is_kept_for_the_next_change(
    service, publisher, platform, bridged, session_factory
):
    """Any failure once the message exists, not only a rate limit: posting
    again would leave the empty one above the new one."""
    platform.open_unfilled.add("turn-1")
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: len(platform.of("opened")) == 1)
    [opened] = platform.of("opened")
    assert (await _turn_post(session_factory)).external_post_id == opened.ref

    await _step(
        service,
        bridged.room_id,
        item_id="tool-1",
        kind="tool-activity",
        status="in-progress",
        revision=1,
        title="Ran `pytest`",
    )
    await platform.wait_until(lambda: len(_turns(platform)) == 1)
    [drawn] = _turns(platform)
    assert (drawn.call, drawn.ref) == ("update_rich", opened.ref)
    assert platform.of("post_rich") == []


async def test_an_ended_turn_whose_card_could_not_be_drawn_backs_off_as_usual(
    service, publisher, platform, bridged
):
    """Keeping the message is not the draw succeeding: the retry still widens."""
    platform.open_unfilled.add("turn-1")
    await _turn(service, bridged.room_id, "completed", 1)
    await platform.wait_until(lambda: len(platform.of("opened")) == 1)

    assert publisher._retries.waits[_key("turn-1")] == 10.0


async def test_an_ended_turn_refused_for_good_is_not_tried_again(
    service, publisher, platform, bridged, monkeypatch
):
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform.turn_post_errors["turn-1"] = RefusedForGood("Content too large", text="")
    await _turn(service, bridged.room_id, "completed", 1)
    await platform.wait_until(lambda: platform.post_attempts >= 1)
    await asyncio.sleep(0.5)

    assert platform.post_attempts == 1
    assert _key("turn-1") not in publisher._retries.waits


async def test_an_ended_turn_refused_for_now_is_tried_again(
    service, publisher, platform, bridged, monkeypatch
):
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform.turn_post_errors["turn-1"] = RichContentFailed("refused", text="")
    await _turn(service, bridged.room_id, "completed", 1)
    await platform.wait_until(lambda: platform.post_attempts >= 3)

    del platform.turn_post_errors["turn-1"]
    await platform.wait_until(lambda: len(_turns(platform)) == 1)


async def test_an_ended_turn_refused_a_bounded_number_of_times_is_then_dropped(
    service, publisher, platform, bridged, monkeypatch, caplog
):
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform.turn_post_errors["turn-1"] = RefusedForNow("not found", text="")
    await _turn(service, bridged.room_id, "completed", 1)
    await platform.wait_until(
        lambda: platform.post_attempts >= publisher_module._MAX_REFUSALS
    )
    await asyncio.sleep(1.0)

    assert platform.post_attempts == publisher_module._MAX_REFUSALS
    assert _key("turn-1") not in publisher._retries.refusals
    assert "refused it 5 times in a row; dropping it." in caplog.text


async def test_the_asking_message_is_marked_once_on_a_turns_first_draw(
    service, publisher, platform, bridged
):
    """A platform that refuses the mark is asked once per pass, not twice."""
    asked = 0
    refuse = platform.mark_activity

    async def refused(*args, **kwargs):
        nonlocal asked
        asked += 1
        await refuse(*args, **kwargs)
        raise ActivityMarkRefused("No permission to react here.")

    platform.mark_activity = refused  # type: ignore[method-assign]
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: len(_turns(platform)) == 1)

    assert asked == 1


async def test_a_running_turn_is_not_redrawn_every_few_seconds_for_its_clock(
    service, session_factory, bridged, listener, online, monkeypatch
):
    """Slack takes about fifty edits a minute for a whole workspace. A clock
    redrawn every five seconds spends that on cards where nothing happened, so
    it moves once a minute and every real change still goes out at once."""
    monkeypatch.setattr(publisher_module, "_TICK_SECONDS", 0.05)
    platform = RecordingPlatform(redraws_for_elapsed_time=True)
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    try:
        await _turn(service, bridged.room_id, "running", 1)
        await platform.wait_until(lambda: len(_turns(platform)) == 1)
        await asyncio.sleep(2.5)
        assert len(_turns(platform)) == 1

        await _step(
            service,
            bridged.room_id,
            item_id="tool-1",
            kind="tool-activity",
            status="in-progress",
            revision=1,
            title="Ran `pytest`",
        )
        await platform.wait_until(lambda: len(_turns(platform)) == 2)
    finally:
        await publisher.stop()


async def test_a_message_the_platform_closes_on_its_own_is_redrawn_just_after(
    service, session_factory, bridged, listener, online, monkeypatch
):
    """Slack closes a stream ten minutes after it opens and marks the steps
    still running as failed. Left to the clock, that could show for a minute."""
    monkeypatch.setattr(publisher_module, "_TICK_SECONDS", 0.05)
    monkeypatch.setattr(
        publisher_module, "_AFTER_PLATFORM_CLOSE", timedelta(seconds=0.1)
    )
    platform = RecordingPlatform(redraws_for_elapsed_time=True, closes_in=0.5)
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    try:
        await _turn(service, bridged.room_id, "running", 1)
        await platform.wait_until(lambda: len(_turns(platform)) == 1)
        await platform.wait_until(lambda: len(_turns(platform)) == 2)
        assert _turns(platform)[1].call == "update_rich"

        await asyncio.sleep(1.0)
        assert len(_turns(platform)) == 2, "once, and then the clock again"
    finally:
        await publisher.stop()


async def test_the_clock_asks_for_a_redraw_when_its_minute_turns_and_edits_are_taken():
    publisher = _bare_publisher()
    platform = publisher._adapter
    platform.redraws_for_elapsed_time = True  # type: ignore[misc]
    now = datetime.now(UTC)
    for turn_id in ("due", "later"):
        publisher._live_turns[_key(turn_id)] = AGENT
    publisher._online_seen[AGENT] = True
    publisher._remembered(_key("due")).clock_due = now - timedelta(seconds=1)
    publisher._remembered(_key("later")).clock_due = now + timedelta(seconds=30)

    platform.held_for = 4.0  # type: ignore[attr-defined]
    publisher._tick(now)
    assert publisher._pending == {}

    platform.held_for = 0.0  # type: ignore[attr-defined]
    publisher._tick(now)
    assert publisher._pending == {_key("due"): publisher_module._CLOCK}


async def test_new_work_goes_ahead_of_retries_and_retries_ahead_of_the_clock():
    """A new turn's card and 👀 must not wait behind every running card's clock,
    nor behind every card a rate limit sent back at the same moment."""
    publisher = _bare_publisher()
    for turn_id in ("old-1", "old-2", "old-3"):
        publisher._enqueue(_key(turn_id), publisher_module._CLOCK)
    publisher._enqueue(_key("retry"), publisher_module._SOON)
    publisher._enqueue(_key("new"), publisher_module._NOW)
    # Something happened on a turn that was only waiting for its clock.
    publisher._enqueue(_key("old-3"), publisher_module._NOW)

    order = [(await publisher._next())[0][3] for _ in range(5)]

    assert order == ["new", "old-3", "retry", "old-1", "old-2"]
    assert publisher._pending == {}


async def test_a_clock_redraw_the_platform_refuses_is_dropped_but_a_change_is_retried(
    monkeypatch,
):
    """The next minute redraws the clock anyway; a real change is still owed."""
    publisher = _bare_publisher()
    handled: list[tuple[str, ...]] = []

    async def handle(key: tuple[str, ...]) -> None:
        handled.append(key)
        raise RichContentThrottled(retry_after=0.05, text="")

    monkeypatch.setattr(publisher, "_handle", handle)
    publisher._enqueue(_key("clock"), publisher_module._CLOCK)
    publisher._enqueue(_key("change"), publisher_module._NOW)
    running = asyncio.create_task(publisher._run())
    await asyncio.sleep(0.4)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    assert handled.count(_key("clock")) == 1
    assert handled.count(_key("change")) > 1


async def test_a_turn_whose_rows_were_pruned_is_no_longer_watched(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: len(_turns(platform)) == 1)
    assert _key("turn-1") in publisher._live_turns

    async with session_factory() as db, db.begin():
        await db.execute(
            delete(AgentSessionActivityItem).where(
                AgentSessionActivityItem.turn_id == "turn-1"
            )
        )
    publisher._enqueue(_key("turn-1"), publisher_module._NOW)
    await platform.wait_until(lambda: _key("turn-1") not in publisher._live_turns)


# ── Stopping ─────────────────────────────────────────────────────────────────


async def test_a_task_that_died_is_logged_on_stopping_and_not_raised(
    service, session_factory, bridged, listener, platform, monkeypatch, caplog
):
    """The tick has no guard of its own, so an online check that raises ends
    it. Stopping logs what ended it rather than raising it, so the bridge
    stopping the publisher goes on to close its connection, and a second stop
    has nothing left to raise."""
    monkeypatch.setattr(publisher_module, "_TICK_SECONDS", 0.01)
    answering = True
    refused = asyncio.Event()

    def online(_agent_id: str) -> bool:
        if answering:
            return True
        refused.set()
        raise RuntimeError("the connection registry is gone")

    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: len(_turns(platform)) == 1)
    answering = False
    await asyncio.wait_for(refused.wait(), 5)

    with caplog.at_level("ERROR"):
        await publisher.stop()
        await publisher.stop()

    died = [r for r in caplog.records if "stopped on an error" in r.getMessage()]
    assert len(died) == 1
    assert "tick" in died[0].getMessage()


# ── Work threads (`!work-threads`) ───────────────────────────────────────────


@dataclass
class WorkThreadPlatform(RecordingPlatform):
    """A platform with work threads, recording the work messages it is asked for."""

    hosts: bool = True
    # The question each work-message call was told the turn answers.
    asked: list[AskedQuestion | None] = field(default_factory=list)
    # Where each removal was told the turn's session is.
    session_refs: list[str | None] = field(default_factory=list)
    # How each ending was told to name the turn's end.
    endings: list[WorkEnding | None] = field(default_factory=list)
    sessions_ended: list[bool] = field(default_factory=list)

    async def hosts_work_threads(self, channel_id: str) -> bool:
        return self.hosts

    async def open_work_message(
        self,
        channel_id: str,
        agent_name: str,
        text: str,
        initiator_external_id: str | None,
        asked: AskedQuestion | None = None,
    ) -> str:
        ref = f"work-{self._ref()}"
        self.asked.append(asked)
        self.drawn.append(Drawn("open_work_message", channel_id, ref, None, text))
        return ref

    async def settle_work_message(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        summary: str,
        asked: AskedQuestion | None = None,
        *,
        ending: WorkEnding | None = None,
    ) -> None:
        self.asked.append(asked)
        self.endings.append(ending)
        self.drawn.append(
            Drawn("settle_work_message", channel_id, message_ref, None, summary)
        )

    # A redraw that carries on in a new message, as a stream Slack closed does.
    move_next_update: bool = False
    remove_refused: bool = False
    # Raised for every redraw while set.
    update_error: Exception | None = None

    async def remove_replaced_streams(self, channel_id: str, refs: Any) -> None:
        self.drawn.append(
            Drawn("remove_replaced_streams", channel_id, "", None, list(refs))
        )

    async def remove_status_message(
        self,
        channel_id: str,
        message_ref: str,
        session_ref: str,
        *,
        end_session: bool,
    ) -> None:
        self.session_refs.append(session_ref)
        self.sessions_ended.append(end_session)
        self.drawn.append(
            Drawn("remove_status_message", channel_id, message_ref, None, None)
        )
        if self.remove_refused:
            raise RemovalFailed("refused")

    async def update_rich(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        content: Any,
        thread_root_id: str | None,
    ) -> str | None:
        if self.update_error is not None:
            raise self.update_error
        await super().update_rich(
            channel_id, agent_name, message_ref, content, thread_root_id
        )
        if self.move_next_update:
            self.move_next_update = False
            return f"moved-{self._ref()}"
        return None


async def _work_threads_on(session_factory, bridged: BridgedRoom) -> None:
    async with session_factory() as db, db.begin():
        room = await db.get(Room, bridged.room_id)
        assert room is not None
        room.metadata_ = {**(room.metadata_ or {}), WORK_THREADS_ON_KEY: True}


@pytest.fixture
async def work_platform(session_factory, bridged) -> WorkThreadPlatform:
    await _work_threads_on(session_factory, bridged)
    return WorkThreadPlatform()


@pytest.fixture
async def work_publisher(
    session_factory, bridged, listener, work_platform, online
) -> AsyncIterator[AgentSessionActivityPublisher]:
    publisher = _publisher(session_factory, bridged, listener, work_platform, online)
    publisher.start()
    try:
        yield publisher
    finally:
        await publisher.stop()


async def _tool(service, room_id, status, revision, **overrides):
    await _step(
        service,
        room_id,
        item_id="tool-1",
        kind="tool-activity",
        status=status,
        revision=revision,
        title="Ran `pytest`",
        **overrides,
    )


async def _tool_drawn(platform: RecordingPlatform) -> None:
    """Until the turn has been drawn with its first call in it."""
    await platform.wait_until(
        lambda: any(drawn.content.items for drawn in _turns(platform))
    )


async def test_a_root_asked_turn_works_in_a_thread_under_its_own_message(
    service, work_publisher, work_platform, bridged, session_factory
):
    """The work message as the turn starts, the turn in its thread, and with
    no answer, the line the turn ended on written into the work message."""
    platform = work_platform
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: len(_turns(platform)) == 1)
    assert platform.drawn[0].call == "open_work_message", (
        "the work message goes up as the turn starts, ahead of anything the agent posts"
    )

    await _tool(service, bridged.room_id, "in-progress", 1)
    await _tool_drawn(platform)
    [opened] = platform.of("open_work_message")
    assert opened.thread_ref is None, "the work message is at the channel root"
    first = _turns(platform)[0]
    assert first.call == "post_rich"
    assert first.thread_ref == opened.ref

    await _tool(service, bridged.room_id, "completed", 2)
    await _turn(service, bridged.room_id, "completed", 5)
    await platform.wait_until(lambda: bool(platform.of("settle_work_message")))
    last = _turns(platform)[-1]
    assert (last.call, last.ref, last.thread_ref) == (
        "update_rich",
        first.ref,
        opened.ref,
    )
    [settled] = platform.of("settle_work_message")
    assert settled.ref == opened.ref
    assert settled.content.startswith("Worked for "), "no answer: how it ended"
    assert settled.content.endswith("1 tool call.")
    assert len(platform.of("open_work_message")) == 1
    post = await _turn_post(session_factory)
    assert post.thread_ref == opened.ref


async def test_a_turn_with_nothing_to_show_keeps_its_work_message(
    service, work_publisher, work_platform, bridged, session_factory
):
    """Only Switch's own room tools: talking, not work. The work message
    stays all the same, as the record of the turn."""
    await _turn(service, bridged.room_id, "running", 1)
    await _step(
        service,
        bridged.room_id,
        item_id="post-1",
        kind="tool-activity",
        status="completed",
        revision=1,
        title="mcp__switch__post_message",
    )
    await _answer(session_factory, bridged)
    await _turn(service, bridged.room_id, "completed", 3)
    await work_platform.wait_until(
        lambda: bool(work_platform.of("settle_work_message"))
    )
    [opened] = work_platform.of("open_work_message")
    assert work_platform.of("settle_work_message")[0].ref == opened.ref
    assert work_platform.of("remove_status_message") == []
    post = await _turn_post(session_factory)
    assert post.folded_into is None


async def test_room_tools_are_left_out_of_the_plan_and_its_count(
    service, work_publisher, work_platform, bridged, session_factory
):
    await _worked(service, bridged.room_id)
    await _tool(service, bridged.room_id, "completed", 2)
    await _step(
        service,
        bridged.room_id,
        item_id="read-1",
        kind="tool-activity",
        status="completed",
        revision=1,
        title="mcp__switch__read_context",
    )
    await _turn(service, bridged.room_id, "completed", 5)
    await work_platform.wait_until(
        lambda: bool(work_platform.of("settle_work_message"))
    )
    [settled] = work_platform.of("settle_work_message")
    assert settled.content.endswith(" 1 tool call."), settled.content


async def test_a_root_asked_turn_that_failed_is_shown_without_steps(
    service, work_publisher, work_platform, bridged
):
    await _turn(service, bridged.room_id, "running", 1)
    await _turn(service, bridged.room_id, "error", 2)
    await work_platform.wait_until(lambda: bool(work_platform.of("open_work_message")))
    [opened] = work_platform.of("open_work_message")
    await work_platform.wait_until(lambda: len(_turns(work_platform)) >= 1)
    assert _turns(work_platform)[0].thread_ref == opened.ref
    await work_platform.wait_until(
        lambda: bool(work_platform.of("settle_work_message"))
    )
    [settled] = work_platform.of("settle_work_message")
    assert settled.content.startswith("Turn ended with an error.")


async def test_a_turn_asked_in_a_thread_keeps_its_work_there(
    service, work_publisher, work_platform, bridged
):
    await _step(
        service,
        bridged.room_id,
        item_id="turn",
        kind="turn",
        status="running",
        revision=1,
        message_id="sw_reply",
    )
    await _tool(service, bridged.room_id, "in-progress", 1, message_id="sw_reply")
    await work_platform.wait_until(lambda: len(_turns(work_platform)) >= 1)
    assert _turns(work_platform)[0].thread_ref == ASKED_POST
    assert work_platform.of("open_work_message") == []


async def test_a_channel_without_work_threads_keeps_turns_in_the_askers_thread(
    service, work_publisher, work_platform, bridged
):
    """A DM, on Slack: the platform says it has no work threads there."""
    work_platform.hosts = False
    await _turn(service, bridged.room_id, "running", 1)
    [first] = await work_platform.wait_for(1)
    assert (first.call, first.thread_ref) == ("post_rich", ASKED_POST)
    assert work_platform.of("open_work_message") == []


async def test_without_the_room_setting_turns_stay_in_the_askers_thread(
    service, session_factory, bridged, listener, online
):
    platform = WorkThreadPlatform()
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    try:
        await _turn(service, bridged.room_id, "running", 1)
        [first] = await platform.wait_for(1)
        assert (first.call, first.thread_ref) == ("post_rich", ASKED_POST)
        assert platform.of("open_work_message") == []
    finally:
        await publisher.stop()


async def test_a_root_asked_card_goes_to_the_channel_root_with_work_threads(
    service, work_publisher, work_platform, bridged
):
    """A card in the work thread would mention the asker and make them follow
    it; it goes where the question was, as the answer does."""
    work_platform.broadcasts_thread_replies = True
    await _turn(service, bridged.room_id, "running", 1)
    await _open(service, bridged.room_id, thread_id=ASKED)
    await work_platform.wait_until(
        lambda: any(isinstance(d.content, RequestCard) for d in work_platform.drawn)
    )
    [card] = [d for d in work_platform.drawn if isinstance(d.content, RequestCard)]
    assert card.thread_ref is None


async def test_the_asker_is_handed_to_the_stream_and_the_work_session(
    service, work_publisher, work_platform, bridged, monkeypatch
):
    """Who the turn answers, whatever thread it is drawn in: the mention rule
    answers nobody in a thread on Slack, which left the agent session opened
    for the bot and the stream with nobody to address."""
    asked = AsyncMock(return_value="UASKER")
    monkeypatch.setattr(publisher_module, "asker_account", asked)
    initiators: list[str | None] = []
    opened = work_platform.open_work_message

    async def open_work_message(channel_id, agent_name, text, initiator, asked=None):
        initiators.append(initiator)
        return await opened(channel_id, agent_name, text, initiator, asked)

    work_platform.open_work_message = open_work_message  # type: ignore[method-assign]
    await _turn(service, bridged.room_id, "running", 1)
    await _tool(service, bridged.room_id, "in-progress", 1)
    await work_platform.wait_until(lambda: len(_turns(work_platform)) >= 1)
    assert initiators == ["UASKER"]
    assert _turns(work_platform)[0].content.recipient_external_id == "UASKER"


async def _answer(
    session_factory,
    bridged: BridgedRoom,
    *,
    body: str = "It's 15:59.",
    mapped: bool = True,
    content: dict | None = None,
) -> str:
    """The agent's message at the channel root, as the room recorded it."""
    event_id = f"sw_answer_{uuid.uuid4().hex[:8]}"
    async with session_factory() as db, db.begin():
        agent = await db.get(Agent, AGENT)
        assert agent is not None
        seq = (
            await db.scalar(
                select(func.coalesce(func.max(Message.seq), 0)).where(
                    Message.room_id == bridged.room_id
                )
            )
        ) + 1
        db.add(
            Message(
                seq=seq,
                room_id=bridged.room_id,
                transport_event_id=event_id,
                sender_id=f"@{AGENT}:example.test",
                sender_client_id=agent.client_id,
                event_type="m.room.message",
                msgtype="m.text",
                body=body,
                content=content or {"msgtype": "m.text", "body": body},
            )
        )
        if mapped:
            db.add(
                BridgeMessageMap(
                    bridge_id=bridged.bridge_id,
                    external_channel_id=bridged.channel_id,
                    transport_event_id=event_id,
                    external_post_id=f"{event_id}-post",
                )
            )
    return event_id


async def _map(session_factory, bridged: BridgedRoom, event_id: str) -> None:
    async with session_factory() as db, db.begin():
        db.add(
            BridgeMessageMap(
                bridge_id=bridged.bridge_id,
                external_channel_id=bridged.channel_id,
                transport_event_id=event_id,
                external_post_id=f"{event_id}-post",
            )
        )


async def _worked(service, room_id) -> None:
    await _turn(service, room_id, "running", 1)
    await _tool(service, room_id, "in-progress", 1)


async def test_an_answered_turn_keeps_its_work_message_and_thread(
    service, work_publisher, work_platform, bridged, session_factory
):
    """The work message stays where it was and says how the turn went, its
    thread of steps under it: nothing is folded into the answer or deleted,
    so the session stays listed in the asker's Agents & tools."""
    platform = work_platform
    await _worked(service, bridged.room_id)
    await _tool_drawn(platform)
    [opened] = platform.of("open_work_message")
    await _answer(session_factory, bridged)
    await _tool(service, bridged.room_id, "completed", 2)
    await _turn(service, bridged.room_id, "completed", 5)
    await platform.wait_until(lambda: bool(platform.of("settle_work_message")))
    [settled] = platform.of("settle_work_message")
    assert settled.ref == opened.ref
    assert settled.content.startswith("Worked for ")
    assert platform.of("remove_status_message") == []
    post = await _turn_post(session_factory)
    assert post.folded_into is None
    assert post.work_finished_at is not None


async def test_an_interrupted_turn_keeps_the_work_message_even_with_an_answer(
    service, work_publisher, work_platform, bridged, session_factory
):
    platform = work_platform
    await _worked(service, bridged.room_id)
    await _tool_drawn(platform)
    await _answer(session_factory, bridged)
    await _turn(service, bridged.room_id, "interrupted", 5)
    await platform.wait_until(lambda: bool(platform.of("settle_work_message")))
    assert platform.of("settle_work_message")[0].content.startswith("Turn interrupted.")
    [ending] = platform.endings
    assert ending is not None and ending.failed, "drawn with an error mark"
    assert ending.lead == "Stopped:"


async def test_a_turn_carried_on_in_a_new_stream_is_drawn_there_and_kept(
    service, work_publisher, work_platform, bridged, session_factory
):
    platform = work_platform
    await _worked(service, bridged.room_id)
    await _tool_drawn(platform)
    first = _turns(platform)[0]
    platform.move_next_update = True
    await _tool(service, bridged.room_id, "completed", 2)
    await platform.wait_until(lambda: len(_turns(platform)) == 2)
    post = await _turn_post(session_factory)
    assert post.earlier_post_ids == [first.ref]
    moved = post.external_post_id
    assert moved.startswith("moved-")
    await _turn(service, bridged.room_id, "completed", 5)
    await platform.wait_until(lambda: bool(platform.of("settle_work_message")))
    assert _turns(platform)[-1].ref == moved
    assert platform.of("remove_status_message") == []
    [replaced] = platform.of("remove_replaced_streams")
    assert replaced.content == [first.ref], "the closed stream, failed steps and all"


async def test_a_restart_finishes_a_work_thread_whose_ending_had_not_run(
    service, session_factory, bridged, listener, online, work_platform
):
    first = _publisher(session_factory, bridged, listener, work_platform, online)
    first.start()
    try:
        await _worked(service, bridged.room_id)
        await _turn(service, bridged.room_id, "completed", 5)
        await work_platform.wait_until(
            lambda: bool(work_platform.of("settle_work_message"))
        )
    finally:
        await first.stop()
    async with session_factory() as db, db.begin():
        stored = (await db.execute(select(TurnStatusPost))).scalar_one()
        stored.work_finished_at = None

    again = WorkThreadPlatform()
    second = _publisher(session_factory, bridged, listener, again, online)
    second.start()
    try:
        await again.wait_until(lambda: bool(again.of("settle_work_message")))
    finally:
        await second.stop()
    assert (await _turn_post(session_factory)).work_finished_at is not None


# ── Inline (`!work-threads inline`) ──────────────────────────────────────────


@dataclass
class InlinePlatform(WorkThreadPlatform):
    native_stop: bool | None = None
    titles: list[str] = field(default_factory=list)

    def native_stop_available(self) -> bool | None:
        return self.native_stop

    async def open_session(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        initiator_external_id: str | None,
        asked: AskedQuestion | None = None,
    ) -> None:
        self.titles.append(asked.text if asked is not None else "")
        self.drawn.append(
            Drawn("open_session", channel_id, message_ref, None, initiator_external_id)
        )

    async def close_session(
        self, channel_id: str, agent_name: str, message_ref: str, summary: str
    ) -> None:
        self.drawn.append(
            Drawn("close_session", channel_id, message_ref, None, summary)
        )


@pytest.fixture
async def inline_platform(session_factory, bridged) -> InlinePlatform:
    async with session_factory() as db, db.begin():
        room = await db.get(Room, bridged.room_id)
        assert room is not None
        room.metadata_ = {**(room.metadata_ or {}), WORK_THREADS_ON_KEY: "inline"}
    return InlinePlatform()


@pytest.fixture
async def inline_publisher(
    session_factory, bridged, listener, inline_platform, online, monkeypatch
) -> AsyncIterator[AgentSessionActivityPublisher]:
    monkeypatch.setattr(
        publisher_module, "asker_account", AsyncMock(return_value="UASKER")
    )
    publisher = _publisher(session_factory, bridged, listener, inline_platform, online)
    publisher.start()
    try:
        yield publisher
    finally:
        await publisher.stop()


async def test_an_inline_turn_asked_in_a_thread_keeps_its_work_there(
    service, inline_publisher, inline_platform, bridged
):
    await _step(
        service,
        bridged.room_id,
        item_id="turn",
        kind="turn",
        status="running",
        revision=1,
        message_id="sw_reply",
    )
    await inline_platform.wait_until(lambda: bool(inline_platform.of("open_session")))
    [first] = _turns(inline_platform)[:1]
    assert first.thread_ref == ASKED_POST, "a reply in the asker's thread"
    assert first.content.has_session and not first.content.work_thread
    assert first.content.asked is not None, (
        "it names its question: the thread's turns share one session"
    )
    [session] = inline_platform.of("open_session")
    assert session.ref == ASKED_POST, "the session belongs to the thread"


async def test_slacks_stop_on_a_work_message_finds_the_turn_it_shows(
    service, work_publisher, work_platform, bridged
):
    await _worked(service, bridged.room_id)
    await _tool_drawn(work_platform)
    [opened] = work_platform.of("open_work_message")
    target = await work_publisher.stop_target(bridged.channel_id, opened.ref)
    assert target is not None
    assert (target.turn_id, target.running_turn_id) == ("turn-1", "turn-1")


async def test_a_turn_someone_stopped_says_who_in_its_ending(
    service, work_publisher, work_platform, bridged, session_factory
):
    await _worked(service, bridged.room_id)
    await _tool_drawn(work_platform)
    [opened] = work_platform.of("open_work_message")
    await work_publisher.record_stopper(
        bridged.channel_id, opened.ref, "turn-1", "Simon Flack"
    )
    await _turn(service, bridged.room_id, "interrupted", 5)
    await work_platform.wait_until(
        lambda: bool(work_platform.of("settle_work_message"))
    )
    [settled] = work_platform.of("settle_work_message")
    assert settled.content.startswith("Stopped by Simon Flack. Worked for ")
    assert _turns(work_platform)[-1].content.stopped_by == "Simon Flack"
    assert (await _turn_post(session_factory)).stopped_by == "Simon Flack"


async def test_a_stopper_for_another_turn_is_not_kept(
    service, work_publisher, work_platform, bridged, session_factory
):
    await _worked(service, bridged.room_id)
    await _tool_drawn(work_platform)
    [opened] = work_platform.of("open_work_message")
    await work_publisher.record_stopper(
        bridged.channel_id, opened.ref, "turn-0", "Simon Flack"
    )
    assert (await _turn_post(session_factory)).stopped_by is None


# ── Pointing back at the question ────────────────────────────────────────────


async def _asking_message(
    session_factory,
    bridged: BridgedRoom,
    body: str,
    *,
    event_id: str = ASKED,
    sender: str = "@person:example.test",
    sent_at: datetime | None = None,
    mapped_to: str | None = None,
    thread_root: str | None = None,
    group: dict[str, object] | None = None,
) -> None:
    """A person's message, as Switch stored it: by default the one the turn
    answers."""
    async with session_factory() as db, db.begin():
        seq = (
            await db.scalar(
                select(func.coalesce(func.max(Message.seq), 0)).where(
                    Message.room_id == bridged.room_id
                )
            )
        ) + 1
        db.add(
            Message(
                seq=seq,
                room_id=bridged.room_id,
                transport_event_id=event_id,
                sender_id=sender,
                event_type="m.room.message",
                msgtype="m.text",
                body=body,
                content={
                    "msgtype": "m.text",
                    "body": body,
                    **({ATTACHMENT_GROUP_KEY: group} if group is not None else {}),
                },
                thread_root_event_id=thread_root,
                **({"sent_at": sent_at} if sent_at is not None else {}),
            )
        )
        if mapped_to is not None:
            db.add(
                BridgeMessageMap(
                    bridge_id=bridged.bridge_id,
                    external_channel_id=bridged.channel_id,
                    transport_event_id=event_id,
                    external_post_id=mapped_to,
                )
            )


@pytest.mark.parametrize(
    ("body", "snippet"),
    [
        ("@agent how many PRs are open?", "how many PRs are open?"),
        ("@agent  @other   what   now", "what now"),
        ("what now?\n@agent", "what now?"),
        ("what now? @agent @other", "what now?"),
        ("ask @bob about it", "ask @bob about it"),
        ("@agent", ""),
        ("", ""),
        (
            "@agent " + "word " * 30,
            ("word " * 15).strip() + "…",
        ),
    ],
)
def test_a_question_is_named_by_its_start_without_its_mentions(body, snippet):
    assert publisher_module.question_snippet(body) == snippet
    assert len(publisher_module.question_snippet(body)) <= 80


async def test_a_work_thread_is_told_the_question_it_answers(
    service, work_publisher, work_platform, bridged, session_factory
):
    await _asking_message(session_factory, bridged, "@agent how many PRs are open?")
    platform = work_platform
    await _turn(service, bridged.room_id, "running", 1)
    await _tool(service, bridged.room_id, "in-progress", 1)
    await _tool_drawn(platform)
    asked = AskedQuestion(message_ref=ASKED_POST, text="how many PRs are open?")
    assert platform.asked == [asked], "the work message is told what it answers"
    assert all(drawn.content.asked == asked for drawn in _turns(platform))

    await _tool(service, bridged.room_id, "completed", 2)
    await _turn(service, bridged.room_id, "completed", 5)
    await platform.wait_until(lambda: bool(platform.of("settle_work_message")))
    assert platform.asked == [asked, asked], "and so is its ending"


async def test_an_inline_session_is_titled_by_its_question(
    service, inline_publisher, inline_platform, bridged, session_factory
):
    await _asking_message(
        session_factory,
        bridged,
        "@agent how many PRs are open?",
        event_id="sw_reply",
        mapped_to="1700000000.0009",
        thread_root=ASKED,
    )
    platform = inline_platform
    await _thread_turn(service, bridged.room_id, "running", 1)
    await _tool(service, bridged.room_id, "in-progress", 1)
    await platform.wait_until(lambda: bool(platform.of("open_session")))
    assert platform.titles == ["how many PRs are open?"]
    await _tool(service, bridged.room_id, "completed", 2)
    await _thread_turn(service, bridged.room_id, "completed", 5)
    await platform.wait_until(lambda: bool(platform.of("close_session")))
    assert platform.titles == ["how many PRs are open?"], "never retitled"


async def test_a_turn_whose_message_is_not_stored_still_points_at_it(
    service, work_publisher, work_platform, bridged
):
    """The link needs only where it was asked: with no text to name it by,
    the platform names it generically."""
    await _turn(service, bridged.room_id, "running", 1)
    await work_platform.wait_until(lambda: bool(work_platform.asked))
    assert work_platform.asked == [AskedQuestion(message_ref=ASKED_POST, text="")]


async def test_a_bare_mention_points_at_the_question_its_sender_posted_before_it(
    service, work_publisher, work_platform, bridged, session_factory
):
    """Asked in two messages, the question and then a nudge naming the agent:
    the question is what the turn answers."""
    await _asking_message(
        session_factory,
        bridged,
        "how many commits are on this branch?",
        event_id="sw_question",
        mapped_to="1699999990.0001",
    )
    await _asking_message(session_factory, bridged, "@agent")
    await _turn(service, bridged.room_id, "running", 1)
    await work_platform.wait_until(lambda: bool(work_platform.asked))
    assert work_platform.asked == [
        AskedQuestion(
            message_ref="1699999990.0001", text="how many commits are on this branch?"
        )
    ]


@pytest.mark.parametrize(
    ("sender", "minutes_before"),
    [("@someone-else:example.test", 1), ("@person:example.test", 10)],
)
async def test_a_bare_mention_does_not_borrow_another_question(
    service,
    work_publisher,
    work_platform,
    bridged,
    session_factory,
    sender,
    minutes_before,
):
    """Not someone else's message, and not one from long before."""
    await _asking_message(
        session_factory,
        bridged,
        "an older question",
        event_id="sw_question",
        sender=sender,
        sent_at=datetime.now(UTC) - timedelta(minutes=minutes_before),
        mapped_to="1699999990.0001",
    )
    await _asking_message(session_factory, bridged, "@agent")
    await _turn(service, bridged.room_id, "running", 1)
    await work_platform.wait_until(lambda: bool(work_platform.asked))
    assert work_platform.asked == [AskedQuestion(message_ref=ASKED_POST, text="")]


@pytest.mark.parametrize("question_is_the_root", [False, True])
async def test_a_bare_mention_in_a_thread_looks_only_in_that_thread(
    service,
    work_publisher,
    work_platform,
    bridged,
    session_factory,
    question_is_the_root,
):
    """Not the sender's latest message at the root, posted in between: the
    question in the thread the mention was in, or the message that began it."""
    await _asking_message(
        session_factory,
        bridged,
        "the question",
        event_id="sw_root",
        mapped_to="1699999980.0001",
    )
    if not question_is_the_root:
        await _asking_message(
            session_factory,
            bridged,
            "the question in the thread",
            event_id="sw_reply",
            mapped_to="1699999985.0001",
            thread_root="sw_root",
        )
    await _asking_message(
        session_factory,
        bridged,
        "an unrelated message at the root",
        event_id="sw_unrelated",
        mapped_to="1699999990.0001",
    )
    await _asking_message(session_factory, bridged, "@agent", thread_root="sw_root")
    await _turn(service, bridged.room_id, "running", 1)
    await work_platform.wait_until(lambda: bool(work_platform.asked))
    assert work_platform.asked == [
        AskedQuestion("1699999980.0001", "the question")
        if question_is_the_root
        else AskedQuestion("1699999985.0001", "the question in the thread")
    ]


# ── Inline in a thread ───────────────────────────────────────────────────────


async def _thread_turn(service, room_id, status, revision):
    """A turn asked by a reply in the thread `ASKED` began."""
    await _step(
        service,
        room_id,
        item_id="turn",
        kind="turn",
        status=status,
        revision=revision,
        message_id="sw_reply",
    )


async def test_slacks_stop_on_a_thread_finds_the_turn_drawn_there(
    service, inline_publisher, inline_platform, bridged
):
    """Slack's session in a thread belongs to the thread, so its Stop names
    the thread's first message, which is no message of ours."""
    await _thread_turn(service, bridged.room_id, "running", 1)
    await inline_platform.wait_until(lambda: bool(inline_platform.of("open_session")))
    target = await inline_publisher.stop_target(bridged.channel_id, ASKED_POST)
    assert target is not None
    assert (target.turn_id, target.running_turn_id) == ("turn-1", "turn-1")
    assert target.thread_ref == ASKED_POST, "answers to the press go to the thread"
    assert await inline_publisher.stop_target(bridged.channel_id, "elsewhere") is None


async def test_an_inline_turn_in_a_thread_that_only_talked_ends_the_threads_session(
    service, inline_publisher, inline_platform, bridged
):
    platform = inline_platform
    await _thread_turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.of("open_session")))
    [first] = _turns(platform)
    await _thread_turn(service, bridged.room_id, "completed", 3)
    await platform.wait_until(lambda: bool(platform.of("remove_status_message")))
    [removed] = platform.of("remove_status_message")
    assert removed.ref == first.ref, "the status message goes"
    assert platform.session_refs == [ASKED_POST], "and the thread's session ends"


async def test_a_finished_inline_turn_in_a_thread_closes_the_threads_session(
    service, inline_publisher, inline_platform, bridged
):
    platform = inline_platform
    await _thread_turn(service, bridged.room_id, "running", 1)
    await _tool(service, bridged.room_id, "in-progress", 1)
    await platform.wait_until(lambda: bool(platform.of("open_session")))
    await _tool(service, bridged.room_id, "completed", 2)
    await _thread_turn(service, bridged.room_id, "completed", 5)
    await platform.wait_until(lambda: bool(platform.of("close_session")))
    [closed] = platform.of("close_session")
    assert closed.ref == ASKED_POST
    assert platform.of("remove_status_message") == []
    assert all(drawn.content.asked is not None for drawn in _turns(platform)), (
        "every redraw keeps naming its question"
    )


async def test_a_question_asked_in_a_thread_is_pointed_at_with_its_thread(
    service, inline_publisher, inline_platform, bridged, session_factory
):
    """A link to a reply has to name its thread to open on it."""
    await _asking_message(
        session_factory,
        bridged,
        "@agent how many PRs?",
        event_id="sw_reply",
        mapped_to="1700000000.0009",
        thread_root=ASKED,
    )
    await _thread_turn(service, bridged.room_id, "running", 1)
    await inline_platform.wait_until(lambda: len(_turns(inline_platform)) >= 1)
    asked = _turns(inline_platform)[0].content.asked
    assert asked == AskedQuestion("1700000000.0009", "how many PRs?", ASKED_POST)


async def test_slacks_stop_on_a_thread_prefers_the_turn_still_running(
    service, inline_publisher, inline_platform, bridged
):
    """Another turn that started and finished in the thread since is touched
    later, but the one still going is what a Stop there means."""
    await _thread_turn(service, bridged.room_id, "running", 1)
    await inline_platform.wait_until(lambda: len(_turns(inline_platform)) >= 1)
    await _step(
        service,
        bridged.room_id,
        item_id="turn",
        kind="turn",
        status="running",
        revision=1,
        turn_id="turn-2",
        message_id="sw_reply",
    )
    await _step(
        service,
        bridged.room_id,
        item_id="turn",
        kind="turn",
        status="completed",
        revision=3,
        turn_id="turn-2",
        message_id="sw_reply",
    )
    await inline_platform.wait_until(
        lambda: any(d.content.turn.turn_id == "turn-2" for d in _turns(inline_platform))
    )
    await asyncio.sleep(0.3)
    target = await inline_publisher.stop_target(bridged.channel_id, ASKED_POST)
    assert target is not None
    assert target.turn_id == "turn-1"


async def test_a_thread_session_stays_working_while_another_turn_there_runs(
    service, inline_publisher, inline_platform, bridged
):
    platform = inline_platform
    await _thread_turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.of("open_session")))
    for status, revision in (("running", 1), ("completed", 3)):
        await _step(
            service,
            bridged.room_id,
            item_id="turn",
            kind="turn",
            status=status,
            revision=revision,
            turn_id="turn-2",
            message_id="sw_reply",
        )
    await platform.wait_until(lambda: bool(platform.of("remove_status_message")))
    assert platform.sessions_ended == [False], "turn-1 is still working there"
    assert platform.of("close_session") == []

    await _thread_turn(service, bridged.room_id, "completed", 5)
    await platform.wait_until(lambda: len(platform.of("remove_status_message")) == 2)
    assert platform.sessions_ended == [False, True], "the last one ends it"


async def test_a_turn_that_lost_its_ending_does_not_keep_the_session_working(
    service, inline_publisher, inline_platform, bridged, session_factory
):
    """A turn that is over but whose ending was never recorded (dropped after
    repeated failures, say) is not one the thread's session waits for."""
    platform = inline_platform
    await _thread_turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.of("open_session")))
    await _thread_turn(service, bridged.room_id, "completed", 3)
    await platform.wait_until(lambda: bool(platform.of("remove_status_message")))
    async with session_factory() as db, db.begin():
        await db.execute(update(TurnStatusPost).values(work_finished_at=None))
    for status, revision in (("running", 1), ("completed", 3)):
        await _step(
            service,
            bridged.room_id,
            item_id="turn",
            kind="turn",
            status=status,
            revision=revision,
            turn_id="turn-2",
            message_id="sw_reply",
        )
    await platform.wait_until(lambda: len(platform.of("remove_status_message")) == 2)
    assert platform.sessions_ended[-1] is True, "turn-1 is over: turn-2 ends it"


async def test_a_bare_mention_after_a_message_with_files_names_its_text(
    service, work_publisher, work_platform, bridged, session_factory
):
    """A message with two files is two rows, and only the first carries its
    text: the later one, which is the latest, says only its file's name."""
    await _asking_message(
        session_factory,
        bridged,
        "what do you make of these?",
        event_id="sw_files0",
        mapped_to="1699999990.0001",
        group={"id": "g1", "index": 0, "total": 2},
    )
    await _asking_message(
        session_factory,
        bridged,
        "file-2.png",
        event_id="sw_files1",
        mapped_to="1699999990.0002",
        group={"id": "g1", "index": 1, "total": 2},
    )
    await _asking_message(session_factory, bridged, "@agent")
    await _turn(service, bridged.room_id, "running", 1)
    await work_platform.wait_until(lambda: bool(work_platform.asked))
    assert work_platform.asked == [
        AskedQuestion("1699999990.0001", "what do you make of these?")
    ]


async def test_a_root_question_in_a_room_left_on_the_retired_inline_setting_gets_a_work_thread(
    service, inline_publisher, inline_platform, bridged
):
    """`!work-threads inline` is gone; a room that still has it reads as on."""
    await _turn(service, bridged.room_id, "running", 1)
    await inline_platform.wait_until(
        lambda: bool(inline_platform.of("open_work_message"))
    )
    [first] = _turns(inline_platform)
    assert first.thread_ref == inline_platform.of("open_work_message")[0].ref


async def test_slacks_stop_on_a_thread_prefers_a_running_turn_to_a_queued_one(
    service, publisher, platform, bridged
):
    """A queued turn isn't what anyone sees working, and its Stop would be
    refused as not running. The queued turn is drawn after the running one,
    so its row is the newer."""
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: len(_turns(platform)) >= 1)
    await _turn(service, bridged.room_id, "queued", 1, turn_id="turn-2")
    await platform.wait_until(
        lambda: any(d.content.turn.turn_id == "turn-2" for d in _turns(platform))
    )
    target = await publisher.stop_target(bridged.channel_id, ASKED_POST)
    assert target is not None
    assert target.turn_id == "turn-1"


async def test_a_turn_whose_last_redraw_fails_still_settles_its_work_message(
    service, work_publisher, work_platform, bridged
):
    """The work message is a message of its own: a turn whose activity could
    not take its last redraw still gets its ending."""
    platform = work_platform
    await _worked(service, bridged.room_id)
    await _tool_drawn(platform)
    platform.update_error = RefusedForGood("refused", text="")
    await _turn(service, bridged.room_id, "completed", 5)
    await platform.wait_until(lambda: bool(platform.of("settle_work_message")))
    [settled] = platform.of("settle_work_message")
    assert settled.content.startswith("Worked for ")


async def test_a_turn_dropped_before_its_row_is_stored_still_settles_its_work_message(
    service, work_publisher, work_platform, bridged
):
    """The work message went up but the turn's activity was refused for good:
    nothing records the work message, so it is settled as the turn is dropped
    rather than left saying "Working on…"."""
    platform = work_platform
    platform.turn_post_errors["turn-1"] = RefusedForGood("refused", text="")
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.of("open_work_message")))
    await _turn(service, bridged.room_id, "completed", 3)
    await platform.wait_until(lambda: bool(platform.of("settle_work_message")))
    [opened] = platform.of("open_work_message")
    [settled] = platform.of("settle_work_message")
    assert settled.ref == opened.ref
    assert platform.endings[-1] == publisher_module._ORPHAN_ENDING


async def test_a_turn_no_longer_published_here_settles_its_work_message(
    service, work_publisher, work_platform, bridged, session_factory
):
    """The room stopped being published here mid-turn (its channel was
    unlinked): the turn is forgotten, and its work message is told the turn
    is over."""
    platform = work_platform
    await _worked(service, bridged.room_id)
    await _tool_drawn(platform)
    async with session_factory() as db, db.begin():
        room = await db.get(Room, bridged.room_id)
        assert room is not None
        room.external_channel_id = None
    await _tool(service, bridged.room_id, "completed", 2)
    await platform.wait_until(lambda: bool(platform.of("settle_work_message")))
    assert platform.endings[-1] == publisher_module._ORPHAN_ENDING
    assert (await _turn_post(session_factory)).work_finished_at is not None


async def test_a_stream_is_never_addressed_to_the_owner_in_the_askers_place(
    service, publisher, platform, bridged, monkeypatch
):
    """With nobody known to have asked, the stream has no addressee rather
    than the agent's owner: a live stream for someone who did not ask is
    addressed to the wrong person."""
    owner = AsyncMock(return_value="UOWNER")
    monkeypatch.setattr(publisher_module, "notification_recipient", owner)
    await _turn(service, bridged.room_id, "running", 1)
    [first] = await platform.wait_for(1)
    assert first.content.recipient_external_id is None


async def test_an_inline_reply_slack_will_not_delete_is_kept_and_closed(
    service, inline_publisher, inline_platform, bridged
):
    platform = inline_platform
    platform.remove_refused = True
    await _thread_turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: bool(platform.of("open_session")))
    await _thread_turn(service, bridged.room_id, "completed", 3)
    await platform.wait_until(lambda: bool(platform.of("close_session")))
    assert platform.of("remove_status_message"), "it was asked"

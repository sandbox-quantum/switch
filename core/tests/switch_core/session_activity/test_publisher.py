from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from switch_core.bridges.collaboration.adapter import (
    ActivityMarkRefused,
    MessagePartlySent,
    RemovalFailed,
    RequestCard,
    RichContentFailed,
    RichContentThrottled,
    TurnActivity,
)
from switch_core.db.models import (
    Agent,
    AgentSessionActivityItem,
    ApprovalRequest,
    ApprovalRequestPost,
    BridgeMessageMap,
    Client,
    ClientRoom,
    ExternalUser,
    ExternalUserClaim,
    SteeredMessageMark,
    TurnStatusPost,
)
from switch_core.db.stores.room_store import RoomStore
from switch_core.delivery.addressing import AddressingDecision
from switch_core.logging_context import LogContextFilter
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
from switch_core.tenant_context import current_tenant_id, no_tenant

from .bridge_fixtures import (
    BridgedRoom,
    RecordingPlatform,
    RefusedForGood,
    RefusedForNow,
    RemovalRefusedForGood,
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


async def _never_gone(channel_id: str, error: BaseException) -> bool:
    return False


def _publisher(session_factory, bridged, listener, platform, online):
    tenant = current_tenant_id()
    assert tenant is not None
    return AgentSessionActivityPublisher(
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
        bridge_name="Test workspace",
        tenant_id="tenant",
        listener=MagicMock(),
        session_factory=MagicMock(),
        agent_online=Online(),
        channel_gone=_never_gone,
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


async def _deny(service, people) -> None:
    await service.answer_approval(
        AGENT,
        SESSION,
        "req-1",
        answer=pick("deny"),
        answerer=PlatformPerson(people.owner),
    )


async def test_a_card_the_platform_will_never_take_back_gets_its_outcome_once(
    service, publisher, platform, bridged, people, session_factory, monkeypatch
):
    """A card the bridge may neither delete nor edit was asked for again for
    as long as the process ran."""
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform.removes_answered_cards = True
    platform.removal_error = RemovalRefusedForGood("cant_delete_message")
    platform.update_error = RefusedForGood("cant_update_message", text="")
    await _open(service, bridged.room_id)
    [posted] = await platform.wait_for(1)
    await _deny(service, people)
    await platform.wait_until(lambda: bool(platform.of("post_request_outcome")))
    await asyncio.sleep(0.5)

    assert platform.removal_attempts == 1
    [outcome] = platform.of("post_request_outcome")
    assert outcome.ref == posted.ref
    assert platform.of("admin_message") == []
    stored = await _card_post(session_factory)
    assert stored.removed_at is None
    assert stored.outcome_posted_at is not None
    assert publisher._retries.waits == {}


async def test_a_card_refused_its_removal_and_its_redraw_waits_once_a_round(
    service, publisher, platform, bridged, people, session_factory, monkeypatch
):
    """Each refusal set a wait of its own, so the attempts doubled every
    round."""
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    monkeypatch.setattr(publisher_module, "_RETRY_MAX_SECONDS", 0.2)
    platform.removes_answered_cards = True
    platform.removal_error = RemovalFailed("not now")
    platform.update_error = RichContentFailed("not now", text="")
    await _open(service, bridged.room_id)
    await platform.wait_for(1)
    await _deny(service, people)
    await asyncio.sleep(1.5)

    # Waits of 0.05 s and 0.1 s, then 0.2 s each: ten attempts at most.
    assert 3 <= platform.removal_attempts <= 10

    platform.removal_error = None
    await platform.wait_until(lambda: bool(platform.of("remove_publication")))
    assert (await _card_post(session_factory)).removed_at is not None


async def test_a_card_refused_its_removal_alone_is_asked_for_less_and_less_often(
    service, publisher, platform, bridged, people, monkeypatch
):
    """The redraw that followed a refused removal cleared the wait, so the
    removal was asked for again at the shortest wait for ever."""
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform.removes_answered_cards = True
    platform.removal_error = RemovalFailed("not now")
    await _open(service, bridged.room_id)
    await platform.wait_for(1)
    await _deny(service, people)
    await asyncio.sleep(1.0)

    # 0.05 s doubling fits five waits in a second; the shortest wait every
    # time would fit twenty.
    assert 3 <= platform.removal_attempts <= 7
    assert platform.of("update_rich")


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


async def test_a_steered_message_refused_its_mark_is_asked_once(
    service, publisher, platform, bridged, session_factory
):
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: platform.marks == [(ASKED_POST, "working", True)])
    asked: list[str] = []
    real = platform.mark_activity

    async def refused(channel_id, message_ref, **kwargs):
        if message_ref == STEERED_POST:
            asked.append(message_ref)
            raise ActivityMarkRefused("Not a message that takes reactions.")
        await real(channel_id, message_ref, **kwargs)

    platform.mark_activity = refused  # type: ignore[method-assign]
    await _steer(service, session_factory, bridged)
    await platform.wait_until(lambda: asked == [STEERED_POST])
    drawn = len(_turns(platform))
    await _step(
        service,
        bridged.room_id,
        item_id="tool-1",
        kind="tool-activity",
        status="in-progress",
        revision=1,
        title="Ran `pytest`",
    )
    await platform.wait_until(lambda: len(_turns(platform)) > drawn)

    assert asked == [STEERED_POST]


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
    view = SimpleNamespace(
        turn=SimpleNamespace(status="running", background=None), items=[]
    )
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
    host closes its call only when the subagent itself ends. Until then the
    turn is still at work as far as a reader can tell, so its message keeps
    saying so. It has to move when the subagent ends, or it says "running"
    over a subagent long finished; and it has to even when Switch restarted in
    between, so a publisher that never drew the turn still edits the message
    it has.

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
        await platform.wait_until(lambda: len(_turns(platform)) == 2)
        await _turn(service, bridged.room_id, "completed", 3)
        await asyncio.sleep(0.5)
        ended = len(_turns(platform))
        shown = _turns(platform)[-1].content
        assert shown.turn.status == "running"
        assert [(i.subagent, i.status) for i in shown.items] == [(True, "in-progress")]
        assert platform.marks[-1] == (ASKED_POST, "working", True)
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
        assert last.content.turn.status == "completed"
        assert [(i.subagent, i.status) for i in last.content.items] == [
            (True, "completed")
        ]
        await platform.wait_until(lambda: platform.marks[-1][2] is False)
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


class _GoneRefusal(RichContentFailed):
    """What `_GonePlatform` reads as a channel gone for good."""


class _GonePlatform(RecordingPlatform):
    @classmethod
    def refused_as_gone(cls, exc: BaseException) -> bool:
        return isinstance(exc, _GoneRefusal)


async def test_a_turn_refused_because_its_channel_is_gone_unlinks_the_room(
    service, session_factory, bridged, listener, online, monkeypatch, caplog
):
    """The bridge unlinks the room, and the publisher stops sending there
    rather than retrying the turn for as long as it runs."""
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform = _GonePlatform()
    platform.turn_post_errors["turn-1"] = _GoneRefusal("channel_not_found", text="")
    gone: list[str] = []

    async def channel_gone(channel_id: str, error: BaseException) -> bool:
        gone.append(channel_id)
        async with session_factory() as db, db.begin():
            await RoomStore().clear_bridge(db, bridged.room_id)
        return True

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
        channel_gone=channel_gone,
    )
    publisher.start()
    try:
        await _turn(service, bridged.room_id, "running", 1)
        await platform.wait_until(lambda: bool(gone))
        await _turn(service, bridged.room_id, "completed", 2)
        await asyncio.sleep(0.5)
    finally:
        await publisher.stop()

    assert gone == [bridged.channel_id]
    assert platform.post_attempts == 1
    assert publisher._retries.waits == {}
    assert "Could not post the activity" not in caplog.text


async def test_a_turn_refused_as_gone_but_not_unlinked_is_reported_as_before(
    service, session_factory, bridged, listener, online, caplog
):
    platform = _GonePlatform()
    platform.turn_post_errors["turn-1"] = _GoneRefusal("channel_not_found", text="")
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    try:
        await _turn(service, bridged.room_id, "running", 1)
        await platform.wait_until(lambda: platform.post_attempts >= 1)
    finally:
        await publisher.stop()

    assert "Could not post the activity" in caplog.text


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


async def test_a_refused_mark_is_not_asked_again_as_the_turn_goes_on(
    service, publisher, platform, bridged
):
    """A refusal holds for the life of the turn, so each change to the turn
    would otherwise ask again and log the same warning again."""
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


# ── A platform that cannot edit a sent message ───────────────────────────────


def _attention_posts(platform: RecordingPlatform) -> list:
    return [
        drawn
        for drawn in platform.drawn
        if isinstance(drawn.content, TurnActivity) and drawn.content.status_only
    ]


def _edits(platform: RecordingPlatform) -> list:
    return [
        drawn
        for drawn in platform.drawn
        if drawn.call in ("update_rich", "remove_publication")
    ]


async def _attention_summary(session_factory) -> str | None:
    return (await _turn_post(session_factory)).attention_summary


async def test_a_turn_draws_no_message_where_none_can_be_edited(
    service, publisher, platform, bridged, session_factory
):
    """Its first state would stand for the whole turn: the marks on the asking
    message say it is being worked on, and the row keeps them counted."""
    platform.edits_messages = False
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: platform.marks == [(ASKED_POST, "working", True)])
    post = await _turn_post(session_factory)
    assert post.external_post_id is None
    assert post.mark == "working"

    await _step(
        service,
        bridged.room_id,
        item_id="tool-1",
        kind="tool-activity",
        status="completed",
        revision=1,
        title="Ran `pytest`",
    )
    await _turn(service, bridged.room_id, "completed", 3)
    await platform.wait_until(lambda: len(platform.marks) == 2)

    assert platform.marks[-1] == (ASKED_POST, "working", False)
    assert platform.drawn == []
    assert (await _turn_post(session_factory)).mark is None


async def test_each_new_problem_gets_a_post_of_its_own_where_none_can_be_edited(
    service, publisher, platform, bridged, online, session_factory
):
    platform.edits_messages = False
    online.value = False
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: len(_attention_posts(platform)) == 1)
    [offline] = _attention_posts(platform)
    assert offline.call == "post_rich"
    assert "offline" in offline.content.error_summary
    post = await _turn_post(session_factory)
    assert post.attention_post_id == offline.ref
    assert post.attention_summary == offline.content.error_summary

    # The same problem again is not news.
    await _step(
        service,
        bridged.room_id,
        item_id="tool-1",
        kind="tool-activity",
        status="in-progress",
        revision=1,
        title="Ran `pytest`",
    )
    await asyncio.sleep(0.3)
    assert len(_attention_posts(platform)) == 1

    await _turn(service, bridged.room_id, "error", 2)
    await platform.wait_until(lambda: len(_attention_posts(platform)) == 2)
    failed = _attention_posts(platform)[1]
    assert failed.call == "post_rich"
    assert "couldn't finish" in failed.content.error_summary
    assert (await _turn_post(session_factory)).attention_post_id == failed.ref
    assert _edits(platform) == []


@pytest.mark.parametrize("stalled", ["ended", "offline"])
async def test_a_problem_whose_post_failed_is_posted_after_a_wait_where_none_can_be_edited(
    service, publisher, platform, bridged, online, session_factory, monkeypatch, stalled
):
    """No change to the turn is coming to try it again, and nothing else
    would tell the channel."""
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform.edits_messages = False
    platform.post_error = RichContentFailed("WhatsApp couldn't be reached", text="")
    if stalled == "offline":
        online.value = False
        await _turn(service, bridged.room_id, "running", 1)
    else:
        await _turn(service, bridged.room_id, "error", 1)
    await platform.wait_until(lambda: platform.post_attempts >= 1)

    platform.post_error = None
    await platform.wait_until(lambda: len(_attention_posts(platform)) == 1)

    [posted] = _attention_posts(platform)
    assert posted.content.error_summary == await _attention_summary(session_factory)


async def test_a_cleared_problem_posts_nothing_and_one_that_returns_posts_again(
    service, publisher, platform, bridged, online, session_factory
):
    platform.edits_messages = False
    online.value = False
    await _turn(service, bridged.room_id, "running", 1)
    await platform.wait_until(lambda: len(_attention_posts(platform)) == 1)

    online.value = True
    await wait_until_not_none(lambda: _when_none(_attention_summary(session_factory)))
    post = await _turn_post(session_factory)
    assert post.attention_post_id is None
    assert len(platform.drawn) == 1

    online.value = False
    await platform.wait_until(lambda: len(_attention_posts(platform)) == 2)
    again = _attention_posts(platform)[1]
    assert "offline" in again.content.error_summary
    assert (await _turn_post(session_factory)).attention_post_id == again.ref
    assert _edits(platform) == []


async def _when_none(read) -> bool | None:
    """True once `read` answers None, for `wait_until_not_none`."""
    return True if await read is None else None


async def test_an_attention_post_is_not_repeated_after_a_restart(
    service, session_factory, bridged, listener, online
):
    online.value = False
    platform = RecordingPlatform(edits_messages=False)
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    try:
        await _turn(service, bridged.room_id, "running", 1)
        await platform.wait_until(lambda: len(_attention_posts(platform)) == 1)
    finally:
        await publisher.stop()

    restarted = RecordingPlatform(edits_messages=False)
    publisher = _publisher(session_factory, bridged, listener, restarted, online)
    publisher.start()
    try:
        # The resync hands the running turn to the new publisher.
        await restarted.wait_until(lambda: _key("turn-1") in publisher._live_turns)
        assert restarted.drawn == []
    finally:
        await publisher.stop()


async def _backdate(session_factory, request_id: str = "req-1") -> None:
    async with session_factory() as db, db.begin():
        await db.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.request_id == request_id)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )


async def _settle(service, session_factory, people, how: str) -> None:
    if how == "answered":
        await service.answer_approval(
            AGENT,
            SESSION,
            "req-1",
            answer=pick("allow"),
            answerer=PlatformPerson(people.owner),
        )
    elif how == "expired":
        await _backdate(session_factory)
        expired = await service.expire_due()
        assert [row.request_id for row in expired] == ["req-1"]
    else:
        await service.close_approval(AGENT, SESSION, "req-1")


def _outcomes(platform: RecordingPlatform) -> list:
    return platform.of("post_request_outcome")


@pytest.mark.parametrize(
    ("how", "state"),
    [("answered", "resolved"), ("expired", "resolved"), ("closed", "closed")],
)
async def test_a_settled_card_gets_one_reply_saying_so_where_it_cannot_be_redrawn(
    service, publisher, platform, bridged, people, session_factory, how, state
):
    platform.edits_messages = False
    await _open(
        service,
        bridged.room_id,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    [card] = await platform.wait_for(1)

    await _settle(service, session_factory, people, how)
    await platform.wait_until(lambda: bool(_outcomes(platform)))

    [outcome] = _outcomes(platform)
    assert outcome.ref == card.ref
    assert outcome.channel_id == bridged.channel_id
    assert outcome.content.reference.handle == card.content.reference.handle
    assert outcome.content.request.state == state
    if how == "answered":
        assert outcome.content.request.result.result.option_id == "allow"
        assert outcome.content.request.decided_by.surface == "slack"
    assert (await _card_post(session_factory)).outcome_posted_at is not None
    assert _edits(platform) == []


async def test_a_settled_cards_reply_is_not_repeated_after_a_restart(
    service, session_factory, bridged, listener, online, people
):
    platform = RecordingPlatform(edits_messages=False)
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    publisher.start()
    try:
        await _open(service, bridged.room_id)
        await platform.wait_for(1)
        await _settle(service, session_factory, people, "answered")
        await platform.wait_until(lambda: bool(_outcomes(platform)))
    finally:
        await publisher.stop()

    restarted = RecordingPlatform(edits_messages=False)
    publisher = _publisher(session_factory, bridged, listener, restarted, online)
    publisher.start()
    try:
        # The resync looks again at cards settled in the last few minutes.
        await asyncio.sleep(0.5)
        assert restarted.drawn == []
    finally:
        await publisher.stop()


async def test_two_publishers_on_one_bridge_reply_once(
    service, session_factory, bridged, listener, online, people
):
    platform = RecordingPlatform(edits_messages=False)
    first = _publisher(session_factory, bridged, listener, platform, online)
    second = _publisher(session_factory, bridged, listener, platform, online)
    first.start()
    second.start()
    try:
        await _open(service, bridged.room_id)
        await platform.wait_until(lambda: len(platform.of("post_rich")) == 1)
        await wait_until_not_none(lambda: _posted_ref(session_factory), within=10)
        await _settle(service, session_factory, people, "answered")
        await platform.wait_until(lambda: bool(_outcomes(platform)))
        await asyncio.sleep(0.5)
        assert len(_outcomes(platform)) == 1
        assert platform.outcome_attempts == 1
    finally:
        await first.stop()
        await second.stop()


async def _posted_ref(session_factory) -> str | None:
    return (await _card_post(session_factory)).external_post_id


async def test_a_refused_reply_lets_its_claim_go_and_is_sent_once_on_retry(
    service, publisher, platform, bridged, people, session_factory, monkeypatch
):
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform.edits_messages = False
    platform.outcome_errors = [RichContentFailed("refused", text="")]
    await _open(service, bridged.room_id)
    [card] = await platform.wait_for(1)

    await _settle(service, session_factory, people, "answered")
    await platform.wait_until(lambda: bool(_outcomes(platform)))
    await asyncio.sleep(0.3)

    assert platform.outcome_attempts == 2
    [outcome] = _outcomes(platform)
    assert outcome.ref == card.ref
    assert (await _card_post(session_factory)).outcome_posted_at is not None


async def test_a_reply_sent_in_part_keeps_its_claim(
    service, publisher, platform, bridged, people, session_factory, monkeypatch
):
    """Sending it again would repeat the part already in the chat."""
    monkeypatch.setattr(publisher_module, "_RETRY_MIN_SECONDS", 0.05)
    platform.edits_messages = False
    platform.outcome_errors = [
        MessagePartlySent(platform="Test", first_ref="part-1", delivered=1, total=2)
    ]
    await _open(service, bridged.room_id)
    await platform.wait_for(1)

    await _settle(service, session_factory, people, "answered")
    await platform.wait_until(lambda: platform.outcome_attempts >= 1)
    await asyncio.sleep(0.5)

    assert platform.outcome_attempts == 1
    assert (await _card_post(session_factory)).outcome_posted_at is not None


async def test_an_open_card_is_not_redrawn_when_its_host_goes_offline(
    service, publisher, platform, bridged, online
):
    platform.edits_messages = False
    await _open(service, bridged.room_id)
    [card] = await platform.wait_for(1)

    online.value = False
    await platform.wait_until(lambda: publisher._online_seen.get(AGENT) is False)

    assert platform.drawn == [card]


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


class _Captured(logging.Handler):
    """Records with the context filter applied, as the real handler has it."""

    def __init__(self) -> None:
        super().__init__()
        self.addFilter(LogContextFilter(default_tenant_id="default"))
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


async def test_a_failed_post_names_its_session_room_channel_bridge_and_tenant(
    service, session_factory, bridged, listener, platform, online
):
    """Started with no tenant bound, as a bridge restarted from elsewhere is:
    the line names what it is about as fields, not only in its text."""
    tenant = current_tenant_id()
    captured = _Captured()
    logging.getLogger(publisher_module.__name__).addHandler(captured)
    platform.turn_post_errors["turn-1"] = RefusedForGood("Content too large", text="")
    publisher = _publisher(session_factory, bridged, listener, platform, online)
    with no_tenant():
        publisher.start()
    try:
        await _turn(service, bridged.room_id, "completed", 1)
        await platform.wait_until(lambda: platform.post_attempts >= 1)
        await asyncio.sleep(0.1)
    finally:
        await publisher.stop()
        logging.getLogger(publisher_module.__name__).removeHandler(captured)

    [failed] = [
        r
        for r in captured.records
        if r.getMessage().startswith("Could not post the activity")
    ]
    assert failed.tenant_id == tenant  # type: ignore[attr-defined]
    assert failed.session_id == SESSION  # type: ignore[attr-defined]
    assert failed.agent_id == AGENT  # type: ignore[attr-defined]
    assert failed.room_id == bridged.room_id  # type: ignore[attr-defined]
    assert failed.channel_id == bridged.channel_id  # type: ignore[attr-defined]
    assert failed.bridge_id == bridged.bridge_id  # type: ignore[attr-defined]
    assert failed.bridge_name == "Test workspace"  # type: ignore[attr-defined]
    assert failed.bridge == "collaboration"  # type: ignore[attr-defined]

from __future__ import annotations

import logging

import pytest
from sqlalchemy import select, update

from switch_core.addressing import owner_only_policy
from switch_core.bridges.collaboration.models import InboundInteraction, InboundMessage
from switch_core.bridges.collaboration.session.refusal import Refused
from switch_core.bridges.collaboration.session.renderers import (
    ANSWER_ACTION,
    PICKS_ACTION,
    position_action,
)
from switch_core.db.models import Agent, ApprovalRequest, ApprovalRequestPost
from switch_core.session_activity.bridge_answers import Answered, ApprovalAnswers
from switch_core.session_activity.service import (
    ApprovalOption,
    Question,
    QuestionOption,
)

from .bridge_fixtures import BridgedRoom, RecordingPlatform, make_bridged_room
from .conftest import AGENT

SESSION = "session-demo"
CARD_POST = "1700000000.0002"
TOKEN = "tok-abc"


@pytest.fixture
async def bridged(session_factory, people) -> BridgedRoom:
    async with session_factory() as db, db.begin():
        return await make_bridged_room(db, member=AGENT)


@pytest.fixture
async def card(service, session_factory, bridged) -> ApprovalRequestPost:
    await service.open_approval(
        AGENT,
        SESSION,
        request_id="req-1",
        turn_id="turn-1",
        kind="approval",
        title="Deploy?",
        detail=None,
        questions=[],
        options=[
            ApprovalOption("allow", "Allow", "accept"),
            ApprovalOption("deny", "Deny", "decline"),
        ],
        room_id=bridged.room_id,
        thread_id=None,
        expires_at=None,
    )
    post = ApprovalRequestPost(
        bridge_id=bridged.bridge_id,
        agent_id=AGENT,
        session_id=SESSION,
        request_id="req-1",
        token=TOKEN,
        handle="A1",
        external_channel_id=bridged.channel_id,
        external_post_id=CARD_POST,
    )
    async with session_factory() as db, db.begin():
        db.add(post)
    return post


class Identify:
    def __init__(self, mxid: str | None) -> None:
        self.mxid = mxid

    async def __call__(self, _actor) -> str | None:
        return self.mxid


def _answers(
    service, session_factory, bridged, mxid, platform=None, direct_chats=frozenset()
):
    platform = platform or RecordingPlatform()
    return ApprovalAnswers(
        bridge_id=bridged.bridge_id,
        service=service,
        session_factory=session_factory,
        identify=Identify(mxid),
        is_first_reply=platform.is_first_reply,
        is_direct_chat=lambda channel_id: channel_id in direct_chats,
    )


def _press(bridged, action_id, token=TOKEN, message_ref=CARD_POST):
    return InboundInteraction(
        channel_id=bridged.channel_id,
        sender_id="U1",
        sender_name="person",
        sender_display_name="person",
        action_id=action_id,
        value=token,
        message_ref=message_ref,
    )


def _typed(bridged, content, root_id=None):
    return InboundMessage(
        channel_id=bridged.channel_id,
        channel_type="channel_public",
        sender_id="U1",
        sender_name="person",
        content=content,
        message_ref="1700000000.0099",
        root_id=root_id,
    )


async def _state(session_factory) -> tuple[str, str | None, str | None]:
    async with session_factory() as db:
        row = (await db.execute(select(ApprovalRequest))).scalar_one()
        return row.state, row.answer, row.answered_by


async def test_a_press_answers_the_card(
    service, session_factory, bridged, card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    outcome = await answers.for_press(_press(bridged, f"{ANSWER_ACTION}:allow"))
    assert outcome == Answered(handle="A1")
    assert await _state(session_factory) == ("answered", "allow", people.owner)


async def test_a_press_by_position_answers_the_card(
    service, session_factory, bridged, card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    outcome = await answers.for_press(_press(bridged, position_action(2)))
    assert outcome == Answered(handle="A1")
    assert (await _state(session_factory))[1] == "deny"


async def test_someone_who_may_not_address_the_agent_is_refused(
    service, session_factory, bridged, card, people
):
    async with session_factory() as db, db.begin():
        await db.execute(
            update(Agent)
            .where(Agent.id == AGENT)
            .values(addressing_policy=owner_only_policy([]).model_dump())
        )
    answers = _answers(service, session_factory, bridged, people.stranger)
    outcome = await answers.for_press(_press(bridged, f"{ANSWER_ACTION}:allow"))
    assert isinstance(outcome, Refused)
    assert "may not address this agent" in outcome.told()
    assert (await _state(session_factory))[0] == "open"


async def test_a_refusal_names_the_thread_a_threaded_card_is_in(
    service, session_factory, bridged, card, people
):
    async with session_factory() as db, db.begin():
        await db.execute(
            update(ApprovalRequestPost).values(thread_ref="1700000000.0001")
        )
        await db.execute(
            update(Agent)
            .where(Agent.id == AGENT)
            .values(addressing_policy=owner_only_policy([]).model_dump())
        )
    answers = _answers(service, session_factory, bridged, people.stranger)
    outcome = await answers.for_text(_typed(bridged, "A1 1"))
    assert isinstance(outcome, Refused)
    assert outcome.card_ref == "1700000000.0001"


async def test_a_refusal_names_a_top_level_card_as_its_own_thread(
    service, session_factory, bridged, card, people
):
    answers = _answers(service, session_factory, bridged, None)
    outcome = await answers.for_text(_typed(bridged, "A1 1"))
    assert isinstance(outcome, Refused)
    assert outcome.card_ref == CARD_POST


async def test_a_press_on_another_message_is_refused(
    service, session_factory, bridged, card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    outcome = await answers.for_press(
        _press(bridged, f"{ANSWER_ACTION}:allow", message_ref="elsewhere")
    )
    assert isinstance(outcome, Refused)
    assert (await _state(session_factory))[0] == "open"


async def test_a_token_this_table_does_not_know_is_left_to_others(
    service, session_factory, bridged, card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    assert (
        await answers.for_press(_press(bridged, f"{ANSWER_ACTION}:allow", "nope"))
        is None
    )
    assert await answers.for_press(_press(bridged, "someone-else:thing")) is None


async def test_no_identity_is_refused(service, session_factory, bridged, card):
    answers = _answers(service, session_factory, bridged, None)
    outcome = await answers.for_press(_press(bridged, f"{ANSWER_ACTION}:allow"))
    assert isinstance(outcome, Refused)
    assert (await _state(session_factory))[0] == "open"


@pytest.mark.parametrize(("typed", "answer"), [("A1 yes", "allow"), ("a1 2", "deny")])
async def test_a_typed_handle_answers_the_card(
    service, session_factory, bridged, card, people, typed, answer
):
    answers = _answers(service, session_factory, bridged, people.owner)
    assert await answers.for_text(_typed(bridged, typed)) == Answered(handle="A1")
    assert (await _state(session_factory))[1] == answer


async def test_a_bare_yes_answers_only_as_the_first_reply(
    service, session_factory, bridged, card, people
):
    later = RecordingPlatform(first_reply=False)
    answers = _answers(service, session_factory, bridged, people.owner, later)
    assert await answers.for_text(_typed(bridged, "yes", root_id=CARD_POST)) is None
    assert (await _state(session_factory))[0] == "open"

    answers = _answers(service, session_factory, bridged, people.owner)
    assert await answers.for_text(_typed(bridged, "no", root_id=CARD_POST)) == Answered(
        handle="A1"
    )
    assert (await _state(session_factory))[1] == "deny"


async def test_other_messages_are_left_alone(
    service, session_factory, bridged, card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    for content, root in [
        ("R1 yes", None),
        ("A9 yes", None),
        ("yes", None),
        ("sounds good", CARD_POST),
    ]:
        assert await answers.for_text(_typed(bridged, content, root)) is None
    assert (await _state(session_factory))[0] == "open"


@pytest.fixture
async def questions_card(service, session_factory, bridged) -> ApprovalRequestPost:
    await service.open_approval(
        AGENT,
        SESSION,
        request_id="req-q",
        turn_id="turn-1",
        kind="questions",
        title="Two things",
        detail=None,
        options=[],
        questions=[
            Question(
                id="q-env",
                title="Environment",
                prompt="Where?",
                options=[
                    QuestionOption("staging", "Staging", None),
                    QuestionOption("prod", "Production", None),
                ],
                multi_select=False,
                allow_custom_answer=True,
            ),
            Question(
                id="q-checks",
                title="Checks",
                prompt="Which?",
                options=[
                    QuestionOption("lint", "Lint", None),
                    QuestionOption("tests", "Tests", None),
                ],
                multi_select=True,
                allow_custom_answer=False,
            ),
        ],
        room_id=bridged.room_id,
        thread_id=None,
        expires_at=None,
    )
    post = ApprovalRequestPost(
        bridge_id=bridged.bridge_id,
        agent_id=AGENT,
        session_id=SESSION,
        request_id="req-q",
        token="tok-q",
        handle="A2",
        external_channel_id=bridged.channel_id,
        external_post_id="1700000000.0003",
    )
    async with session_factory() as db, db.begin():
        db.add(post)
    return post


async def test_a_typed_answer_answers_every_question(
    service, session_factory, bridged, questions_card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    outcome = await answers.for_text(_typed(bridged, 'A2 q1="use canary"; q2=2,1'))
    assert outcome == Answered(handle="A2")
    async with session_factory() as db:
        row = await db.scalar(
            select(ApprovalRequest).where(ApprovalRequest.request_id == "req-q")
        )
    assert row.state == "answered"
    assert row.answers == [
        {
            "question_id": "q-env",
            "selected_option_ids": [],
            "custom_text": "use canary",
        },
        {
            "question_id": "q-checks",
            "selected_option_ids": ["lint", "tests"],
            "custom_text": None,
        },
    ]


async def test_a_partial_typed_answer_is_refused(
    service, session_factory, bridged, questions_card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    outcome = await answers.for_text(_typed(bridged, "A2 q1=1"))
    assert isinstance(outcome, Refused)
    assert "q2 went unanswered" in outcome.told()


async def test_a_bare_yes_does_not_answer_a_questions_card(
    service, session_factory, bridged, questions_card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    assert (
        await answers.for_text(_typed(bridged, "yes", root_id="1700000000.0003"))
        is None
    )


CONFIRM_POST = "1700000000.0004"
CONFIRM_THREAD = "1700000000.0001"


@pytest.fixture
async def confirm_card(service, session_factory, bridged) -> ApprovalRequestPost:
    await service.open_approval(
        AGENT,
        SESSION,
        request_id="req-c",
        turn_id="turn-1",
        kind="questions",
        title="Create the room?",
        detail=None,
        options=[],
        questions=[
            Question(
                id="q-go",
                title="Create it?",
                prompt="This makes a channel.",
                options=[
                    QuestionOption("yes", "✅ Yes, create it", None),
                    QuestionOption("no", "Not yet", None),
                ],
                multi_select=False,
                allow_custom_answer=False,
            )
        ],
        room_id=bridged.room_id,
        thread_id=None,
        expires_at=None,
    )
    post = ApprovalRequestPost(
        bridge_id=bridged.bridge_id,
        agent_id=AGENT,
        session_id=SESSION,
        request_id="req-c",
        token="tok-c",
        handle="A3",
        external_channel_id=bridged.channel_id,
        external_post_id=CONFIRM_POST,
        thread_ref=CONFIRM_THREAD,
    )
    async with session_factory() as db, db.begin():
        db.add(post)
    return post


async def _confirm_state(session_factory) -> tuple[str, list | None]:
    async with session_factory() as db:
        row = await db.scalar(
            select(ApprovalRequest).where(ApprovalRequest.request_id == "req-c")
        )
    return row.state, row.answers


@pytest.mark.parametrize(
    ("typed", "root_id", "picked"),
    [
        ("yes, create it!", CONFIRM_THREAD, "yes"),
        ("YES CREATE IT", CONFIRM_POST, "yes"),
        ("not yet", CONFIRM_THREAD, "no"),
        ("2", CONFIRM_THREAD, "no"),
    ],
)
async def test_a_reply_in_the_thread_that_is_an_option_answers_the_card(
    service, session_factory, bridged, confirm_card, people, typed, root_id, picked
):
    answers = _answers(service, session_factory, bridged, people.owner)
    outcome = await answers.for_text(_typed(bridged, typed, root_id=root_id))
    assert outcome == Answered(handle="A3")
    state, chosen = await _confirm_state(session_factory)
    assert state == "answered"
    assert chosen[0]["selected_option_ids"] == [picked]


@pytest.mark.parametrize(
    ("typed", "root_id"),
    [
        ("yes, create it and invite Ada", CONFIRM_THREAD),
        ("yes", CONFIRM_THREAD),
        ("3", CONFIRM_THREAD),
        ("yes, create it", None),
        ("yes, create it", "1700000000.0777"),
    ],
)
async def test_anything_else_in_the_thread_is_left_as_chat(
    service, session_factory, bridged, confirm_card, people, typed, root_id
):
    answers = _answers(service, session_factory, bridged, people.owner)
    assert await answers.for_text(_typed(bridged, typed, root_id=root_id)) is None
    assert (await _confirm_state(session_factory))[0] == "open"


async def test_an_option_said_by_someone_who_may_not_answer_is_left_as_chat(
    service, session_factory, bridged, confirm_card, people
):
    async with session_factory() as db, db.begin():
        await db.execute(
            update(Agent)
            .where(Agent.id == AGENT)
            .values(addressing_policy=owner_only_policy([]).model_dump())
        )
    answers = _answers(service, session_factory, bridged, people.stranger)
    outcome = await answers.for_text(
        _typed(bridged, "yes, create it", root_id=CONFIRM_THREAD)
    )
    assert outcome is None
    assert (await _confirm_state(session_factory))[0] == "open"


async def test_a_plain_reply_does_not_answer_a_card_of_several_questions(
    service, session_factory, bridged, questions_card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    assert (
        await answers.for_text(_typed(bridged, "staging", root_id="1700000000.0003"))
        is None
    )


async def test_someone_who_could_answer_is_told_once_that_the_card_waits(
    service, session_factory, bridged, confirm_card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    first = await answers.waiting_notice(_typed(bridged, "did you do it?"))
    assert first is not None
    assert "waiting for an answer to A3" in first.text
    assert "Answer A3 first; its card shows how." in first.text
    assert first.card_ref == CONFIRM_THREAD
    assert await answers.waiting_notice(_typed(bridged, "hello?")) is None


async def test_the_waiting_notice_promises_nothing_the_card_may_not_offer(
    service, session_factory, bridged, confirm_card, people
):
    """Whether the card has buttons, which typed form fits it and where a reply
    has to go are all the card's to say. A notice that guessed told people to
    press buttons on cards that had none, and on Discord it arrives by direct
    message, where a typed answer would land nowhere."""
    answers = _answers(service, session_factory, bridged, people.owner)
    waiting = await answers.waiting_notice(_typed(bridged, "did you do it?"))
    assert waiting is not None
    assert "button" not in waiting.text.lower()
    assert "`" not in waiting.text


async def test_nobody_is_told_once_the_card_is_answered(
    service, session_factory, bridged, confirm_card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    await answers.for_text(_typed(bridged, "A3 1"))
    assert await answers.waiting_notice(_typed(bridged, "did you do it?")) is None


async def test_someone_who_may_not_answer_is_not_told(
    service, session_factory, bridged, confirm_card, people
):
    async with session_factory() as db, db.begin():
        await db.execute(
            update(Agent)
            .where(Agent.id == AGENT)
            .values(addressing_policy=owner_only_policy([]).model_dump())
        )
    answers = _answers(service, session_factory, bridged, people.stranger)
    assert await answers.waiting_notice(_typed(bridged, "anyone there?")) is None


@pytest.fixture
async def several_card(service, session_factory, bridged) -> ApprovalRequestPost:
    await service.open_approval(
        AGENT,
        SESSION,
        request_id="req-m",
        turn_id="turn-1",
        kind="questions",
        title="Which tools?",
        detail=None,
        options=[],
        questions=[
            Question(
                id="q-tools",
                title="Which tools should it use?",
                prompt="Pick all that apply.",
                options=[
                    QuestionOption("github", "GitHub", None),
                    QuestionOption("jira", "Jira", None),
                    QuestionOption("drive", "Google Drive", None),
                ],
                multi_select=True,
                allow_custom_answer=False,
            )
        ],
        room_id=bridged.room_id,
        thread_id=None,
        expires_at=None,
    )
    post = ApprovalRequestPost(
        bridge_id=bridged.bridge_id,
        agent_id=AGENT,
        session_id=SESSION,
        request_id="req-m",
        token="tok-m",
        handle="A4",
        external_channel_id=bridged.channel_id,
        external_post_id="1700000000.0444",
    )
    async with session_factory() as db, db.begin():
        db.add(post)
    return post


def _sent_ticks(bridged, picked: list[str], token: str = "tok-m"):
    return _press(
        bridged, PICKS_ACTION, token=token, message_ref="1700000000.0444"
    ).model_copy(update={"picked": picked})


async def _several_state(session_factory) -> tuple[str, list | None]:
    async with session_factory() as db:
        row = await db.scalar(
            select(ApprovalRequest).where(ApprovalRequest.request_id == "req-m")
        )
    return row.state, row.answers


async def test_several_ticked_options_answer_the_card(
    service, session_factory, bridged, several_card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)

    outcome = await answers.for_press(_sent_ticks(bridged, ["3", "1"]))

    assert outcome == Answered(handle="A4")
    state, chosen = await _several_state(session_factory)
    assert state == "answered"
    assert chosen[0]["selected_option_ids"] == ["github", "drive"]


@pytest.mark.parametrize("picked", [[], ["4"], ["one"], ["١"]])
async def test_ticks_the_card_did_not_offer_are_refused(
    service, session_factory, bridged, several_card, people, picked
):
    answers = _answers(service, session_factory, bridged, people.owner)

    outcome = await answers.for_press(_sent_ticks(bridged, picked))

    assert isinstance(outcome, Refused)
    assert (await _several_state(session_factory))[0] == "open"


async def test_ticks_do_not_answer_a_single_choice_card(
    service, session_factory, bridged, confirm_card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    press = _press(
        bridged, PICKS_ACTION, token="tok-c", message_ref=CONFIRM_POST
    ).model_copy(update={"picked": ["1", "2"]})

    assert isinstance(await answers.for_press(press), Refused)
    assert (await _confirm_state(session_factory))[0] == "open"


# A vote on the card's own post, where the platform's vote carries no token
# (a Signal poll): the card is found by its post, and every check a press
# meets still applies.


def _vote(bridged, picked: list[str], message_ref: str, channel_id: str | None = None):
    return InboundInteraction(
        channel_id=channel_id or bridged.channel_id,
        sender_id="U1",
        sender_name="person",
        sender_display_name="person",
        action_id=PICKS_ACTION,
        value="",
        picked=picked,
        message_ref=message_ref,
    )


async def test_a_vote_answers_an_approval_card_by_its_post(
    service, session_factory, bridged, card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)

    outcome = await answers.for_press(_vote(bridged, ["2"], CARD_POST))

    assert outcome == Answered(handle="A1")
    assert await _state(session_factory) == ("answered", "deny", people.owner)


async def test_a_vote_answers_a_single_choice_question_by_its_post(
    service, session_factory, bridged, confirm_card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)

    outcome = await answers.for_press(_vote(bridged, ["1"], CONFIRM_POST))

    assert outcome == Answered(handle="A3")
    state, chosen = await _confirm_state(session_factory)
    assert state == "answered"
    assert chosen[0]["selected_option_ids"] == ["yes"]


@pytest.mark.parametrize(
    ("picked", "chosen"), [(["3", "1"], ["github", "drive"]), (["2"], ["jira"])]
)
async def test_a_vote_answers_a_card_that_takes_several_by_its_post(
    service, session_factory, bridged, several_card, people, picked, chosen
):
    answers = _answers(service, session_factory, bridged, people.owner)

    outcome = await answers.for_press(_vote(bridged, picked, "1700000000.0444"))

    assert outcome == Answered(handle="A4")
    state, answered = await _several_state(session_factory)
    assert state == "answered"
    assert answered[0]["selected_option_ids"] == chosen


@pytest.mark.parametrize("picked", [["1", "2"], ["3"], ["one"], ["١"]])
async def test_a_vote_the_card_did_not_offer_is_refused(
    service, session_factory, bridged, confirm_card, people, picked
):
    answers = _answers(service, session_factory, bridged, people.owner)

    outcome = await answers.for_press(_vote(bridged, picked, CONFIRM_POST))

    assert isinstance(outcome, Refused)
    assert (await _confirm_state(session_factory))[0] == "open"


async def test_a_vote_from_someone_who_may_not_address_the_agent_is_refused(
    service, session_factory, bridged, card, people
):
    async with session_factory() as db, db.begin():
        await db.execute(
            update(Agent)
            .where(Agent.id == AGENT)
            .values(addressing_policy=owner_only_policy([]).model_dump())
        )
    answers = _answers(service, session_factory, bridged, people.stranger)

    outcome = await answers.for_press(_vote(bridged, ["1"], CARD_POST))

    assert isinstance(outcome, Refused)
    assert "may not address this agent" in outcome.told()
    assert (await _state(session_factory))[0] == "open"


async def test_a_card_settles_on_the_first_vote(
    service, session_factory, bridged, card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)
    assert await answers.for_press(_vote(bridged, ["1"], CARD_POST)) == Answered(
        handle="A1"
    )

    later = await answers.for_press(_vote(bridged, ["2"], CARD_POST))

    assert isinstance(later, Refused)
    assert await _state(session_factory) == ("answered", "allow", people.owner)


async def test_a_vote_on_a_poll_that_names_no_card_is_refused_and_said(
    service, session_factory, bridged, card, people, caplog
):
    """A link prompt's poll, whose token only the process that sent it
    held, or a card no longer kept: nothing else takes the vote up, so the
    voter is told it changed nothing rather than left waiting. Only in a
    direct chat, where a link prompt is sent, are they told how to link
    again."""
    answers = _answers(
        service, session_factory, bridged, people.owner, direct_chats={"D-voter"}
    )

    with caplog.at_level(logging.WARNING):
        unknown = await answers.for_press(_vote(bridged, ["1"], "1700000000.0777"))
        elsewhere = await answers.for_press(
            _vote(bridged, ["1"], CARD_POST, channel_id="C-other")
        )
        direct = await answers.for_press(
            _vote(bridged, ["1"], "1700000000.0888", channel_id="D-voter")
        )

    for refused, post in (
        (unknown, "1700000000.0777"),
        (elsewhere, CARD_POST),
        (direct, "1700000000.0888"),
    ):
        assert isinstance(refused, Refused)
        assert (refused.handle, refused.card_ref) == (None, post)
        assert "no longer knows what that poll asked" in refused.told()
    assert isinstance(unknown, Refused) and isinstance(elsewhere, Refused)
    assert isinstance(direct, Refused)
    assert "linking" not in unknown.told() + elsewhere.told()
    assert "start again in Switch, or use the code" in direct.told()
    assert "matches no card" in caplog.text
    # Taking a vote back sends no positions, and answers nothing.
    assert await answers.for_press(_vote(bridged, [], CARD_POST)) is None
    assert (await _state(session_factory))[0] == "open"


async def test_a_press_without_a_token_still_names_no_card(
    service, session_factory, bridged, card, people
):
    answers = _answers(service, session_factory, bridged, people.owner)

    assert (
        await answers.for_press(_press(bridged, f"{ANSWER_ACTION}:allow", token=""))
        is None
    )
    assert (
        await answers.for_press(_press(bridged, position_action(1), token="")) is None
    )
    assert (await _state(session_factory))[0] == "open"

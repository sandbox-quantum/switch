"""A set of questions, from the recorded fixture to a Slack card.

`test_session_slack_requests.py` is the same journey for an approval. What
differs here is that a form is mostly not pressable: a card can offer controls
only where a single press finishes the answer, so everything else has to be
answerable in words, and the card has to say how in words the parser accepts.

The fixtures are `examples.questions.json`, beside `examples.json` because that
file is agreed wire evidence between the two implementations and stays as it
was recorded. This one has the shapes it has no case for.
"""

from __future__ import annotations

import itertools
import json
import re
from typing import Any

import pytest

from switch_core.bridges.collaboration.session.form import (
    Unanswerable,
    posted_form,
    resolve_text_answer,
)
from switch_core.bridges.collaboration.session.renderers import (
    PICKS_ACTION,
    RequestReference,
)
from switch_core.bridges.collaboration.session.renderers.slack import (
    TICKS_ACTION,
    render_questions,
    render_questions_text,
    render_request,
    ticked_positions,
)
from switch_core.bridges.collaboration.session.text import parse_text_answer
from switch_core.sessions.contract import (
    Answer,
    Question,
    QuestionOption,
    QuestionsResult,
    SnapshotRequest,
)

from .session_fixtures import QUESTIONS_PATH, recorded_requests

FORM = RequestReference(token="opaque-token", handle="R43")
ONE = RequestReference(token="opaque-token", handle="R44")


def _requests(*events: str) -> dict[str, SnapshotRequest]:
    return recorded_requests(QUESTIONS_PATH, *events)


def _form() -> SnapshotRequest:
    """The three-question form: single-select, multi-select, and words."""
    return _requests()["request-form"]


def _one_question() -> SnapshotRequest:
    """The shape a single press can finish."""
    return _requests()["request-one"]


def _sections(blocks: list[dict[str, Any]]) -> list[str]:
    return [block["text"]["text"] for block in blocks if block["type"] == "section"]


def _footer(blocks: list[dict[str, Any]]) -> str:
    context = next(block for block in blocks if block["type"] == "context")
    return str(context["elements"][0]["text"])


def _actions(blocks: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((block for block in blocks if block["type"] == "actions"), None)


# ── What the card shows ──────────────────────────────────────────────────────


def test_every_question_is_numbered_and_so_are_its_own_options() -> None:
    """Two numberings, and an answer is made of both.

    The questions count from 1 across the form and the options count from 1
    within each question, which is what makes `q2=1,3` mean anything. Getting
    either of them out of step with the record would answer a different
    question from the one the reader is looking at.
    """
    blocks = render_questions(_form(), FORM).blocks
    sections = _sections(blocks)

    assert sections[0] == "*Questions*\nBefore I start the migration"
    assert sections[1].startswith("*1. How much should I migrate?*")
    assert "1. All 14 call sites" in sections[1]
    assert "2. The first package only" in sections[1]
    assert sections[2].startswith("*2. Which checks should run before I push?*")
    assert "1. Unit tests" in sections[2]
    assert "3. Lint" in sections[2]
    assert sections[3].startswith("*3. What should the branch be called?*")


def test_an_option_description_is_shown_beside_the_option_it_describes() -> None:
    """It is the difference between the two choices, so it is not decoration."""
    sections = _sections(render_questions(_form(), FORM).blocks)

    assert "All 14 call sites — One commit, nothing left half migrated." in sections[1]


def test_the_form_that_cannot_be_pressed_offers_nothing_to_press() -> None:
    """Several questions, so no single press could ever finish the answer.

    Half-pressed controls with nothing holding the draft would submit whichever
    part was pressed last as if it were the whole form.
    """
    assert _actions(render_questions(_form(), FORM).blocks) is None


def test_one_question_with_one_choice_is_pressable() -> None:
    """The one shape where a press is a complete answer, so it gets buttons."""
    actions = _actions(render_questions(_one_question(), ONE).blocks)

    assert actions is not None
    assert [element["action_id"] for element in actions["elements"]] == [
        "switch:request-answer:staging",
        "switch:request-answer:production",
    ]
    assert {element["value"] for element in actions["elements"]} == {"opaque-token"}


def test_a_multi_select_question_on_its_own_is_ticked_and_sent() -> None:
    """One press is one option and the question asks for as many as apply, so
    the options are checkboxes and one button sends whatever is ticked."""
    request = _amend(_one_question(), multi_select=True)

    blocks = render_questions(request, ONE).blocks
    actions = _actions(blocks)

    assert actions is not None
    boxes, send = actions["elements"]
    assert boxes["type"] == "checkboxes"
    assert boxes["action_id"] == TICKS_ACTION
    assert [option["value"] for option in boxes["options"]] == ["1", "2"]
    assert [option["text"]["text"] for option in boxes["options"]] == [
        "1. Staging",
        "2. Production",
    ]
    assert (send["type"], send["action_id"], send["value"]) == (
        "button",
        PICKS_ACTION,
        "opaque-token",
    )
    assert _footer(blocks) == (
        "Tick all that apply and press Submit, or reply with `R44` and their "
        "numbers, e.g. `R44 1,2`."
    )


def test_more_options_than_slack_draws_as_checkboxes_are_typed() -> None:
    """Some of the options as checkboxes would read as the whole list."""
    request = _amend_questions(_one_question(), [_question(1, 11, True, False)])

    assert _actions(render_questions(request, ONE).blocks) is None


def test_a_multi_select_question_among_others_offers_nothing_to_tick() -> None:
    questions = [_question(1, 2, True, False), _question(2, 2, False, False)]
    request = _amend_questions(_one_question(), questions)

    assert _actions(render_questions(request, ONE).blocks) is None


def test_the_ticks_are_read_from_the_state_of_the_press_that_sends_them() -> None:
    block_id = "switch:request-answer:request-one"
    payload = {
        "state": {
            "values": {
                block_id: {
                    TICKS_ACTION: {
                        "type": "checkboxes",
                        "selected_options": [{"value": "2"}, {"value": "1"}],
                    }
                }
            }
        }
    }

    assert ticked_positions(payload, block_id) == ["2", "1"]
    assert ticked_positions(payload, "another-block") == []
    assert ticked_positions({}, block_id) == []


def test_the_card_carries_nothing_that_names_the_session() -> None:
    """Same rule as the approval card: the token is the only handle Slack gets."""
    rendered = json.dumps(render_questions(_form(), FORM).blocks)

    assert "session-questions" not in rendered
    assert "epoch-questions" not in rendered


# ── What the card tells you to type ──────────────────────────────────────────


@pytest.mark.parametrize("named", ["form", "one"])
def test_the_example_on_the_card_parses_and_answers_that_card(named: str) -> None:
    """The instruction, the grammar and the record are one claim.

    Whatever the footer offers as the answer to copy has to come back through
    the parser as an answer, and that answer has to resolve against the form
    the same card was drawn from. This is the test the approval card did not
    have, and it is exactly what the missing one would have caught: an example
    that reads perfectly well and parses as nothing.

    The footer spans the handle on its own before it spans the example, so the
    example is the last of them — the handle alone is the thing to type first,
    not a whole answer.
    """
    request, reference = (_form(), FORM) if named == "form" else (_one_question(), ONE)

    footer = _footer(render_questions(request, reference).blocks)
    spans = re.findall(r"`([^`]+)`", footer)

    assert spans, f"the card offers no example to copy: {footer}"
    assert spans[0] == reference.handle
    answer = parse_text_answer(spans[-1])
    assert answer is not None, f"the card's own instruction does not parse: {footer}"

    resolved = resolve_text_answer(posted_form(request), answer)
    assert not isinstance(resolved, Unanswerable), resolved


def test_the_example_says_which_question_only_when_there_is_more_than_one() -> None:
    """A form of one question takes a bare number, and saying `q1=` would be noise."""
    assert "Reply with `R44` and your answer, e.g. `R44 1`, or press a button." == (
        _footer(render_questions(_one_question(), ONE).blocks)
    )
    assert _footer(render_questions(_form(), FORM).blocks) == (
        "Reply with `R43` and your answers, e.g. "
        '`R43 q1=1; q2=1,2; q3="your answer"` — every question needs an answer.'
    )


def test_a_question_with_nothing_to_number_is_shown_as_words_to_write() -> None:
    """There is no option 1 on it, so an example offering one would be a lie."""
    request = _amend(_one_question(), options=[], allow_custom_answer=True)

    assert 'Reply with `R44` and your answer, e.g. `R44 "your answer"`.' == _footer(
        render_questions(request, ONE).blocks
    )


def test_a_question_that_offers_nothing_makes_the_card_say_so() -> None:
    """Nothing to press, nothing to number and no words allowed.

    The contract permits it and the host is the one that got it wrong, so the
    card cannot instruct its way out: whatever it told a reader to type would
    be refused by the resolver. Saying the card cannot be answered is the only
    honest thing on it, and it puts the host's mistake where a person can see
    a session is stuck on it.
    """
    request = _amend(_one_question(), options=[], allow_custom_answer=False)

    assert _footer(render_questions(request, ONE).blocks) == (
        "This card cannot be answered: nothing to choose, "
        "and no written answer allowed."
    )


def test_one_unanswerable_question_names_itself_on_a_longer_form() -> None:
    """Every question has to be answered, so one stuck question stops the form.

    Naming the position is the difference between a reader who can tell the
    host which question to fix and one who has to guess.
    """
    questions = list(_form().content.questions)  # type: ignore[union-attr]
    questions[1] = questions[1].model_copy(
        update={"options": [], "multi_select": False, "allow_custom_answer": False}
    )
    request = _amend_questions(_form(), questions)

    assert _footer(render_questions(request, FORM).blocks) == (
        "This card cannot be answered: nothing to choose on q2, "
        "and no written answer allowed."
    )


def test_a_form_that_asks_nothing_makes_the_card_say_so() -> None:
    """The same defect one question short of the last one.

    `questions: []` has no number to type, no word the grammar would take and
    no button, so every reading of it is a card with no way off. Neither reader
    of the contract forbids it, and this is the wrong place to start: refusing
    the event would cost the whole snapshot rather than one card, and would
    have the Python reader reject a shape the TypeScript one accepts.
    """
    request = _amend_questions(_form(), [])

    assert _footer(render_questions(request, FORM).blocks) == (
        "This card cannot be answered: it asks no questions."
    )
    assert _actions(render_questions(request, FORM).blocks) is None


def test_no_form_shape_makes_the_card_offer_an_answer_it_would_refuse() -> None:
    """The card's instruction and the resolver's rules are one claim.

    Enumerated rather than sampled, because both shapes that broke this were
    corners of it: zero options with both flags off reads as a perfectly
    ordinary question, and a form of no questions at all reads as nothing
    unusual until the example comes out empty. So the enumeration starts at
    zero questions rather than one. Every form here either says it cannot be
    answered, or offers an example that parses and resolves against it.
    """
    shapes = [
        (count, multi, custom)
        for count in range(4)
        for multi in (False, True)
        for custom in (False, True)
    ]
    forms = [
        [
            _question(position, *shape)
            for position, shape in enumerate(combination, start=1)
        ]
        for length in range(3)
        for combination in itertools.product(shapes, repeat=length)
    ]

    for questions in forms:
        request = _amend_questions(_form(), questions)
        footer = _footer(render_questions(request, FORM).blocks)
        if footer.startswith("This card cannot be answered"):
            continue

        spans = re.findall(r"`([^`]+)`", footer)
        assert spans, f"no example in {footer!r}"
        answer = parse_text_answer(spans[-1])
        assert answer is not None, f"{footer!r} does not parse"
        resolved = resolve_text_answer(posted_form(request), answer)
        assert not isinstance(resolved, Unanswerable), f"{footer!r}: {resolved}"


# ── The text fallback ────────────────────────────────────────────────────────


def test_the_text_form_carries_the_whole_question_and_the_card_agrees() -> None:
    message = render_questions(_form(), FORM)

    assert message.text == render_questions_text(_form(), FORM)
    assert message.text.startswith("> Request R43: Before I start the migration")
    assert "*2. Which checks should run before I push?*" in message.text
    assert "3. Lint" in message.text


def test_an_option_the_card_had_no_room_for_is_still_in_the_text() -> None:
    """Slack rejects a section over 3000 characters and drops the whole post.

    So a long list is cut on the card and said to be cut, and the message text
    — which has room — keeps every option. The numbering does not shift either
    way, because a number is what an answer is made of.

    What this does not establish is that anyone can read the text of a message
    that also carries blocks. Until that is checked in a real workspace, cutting
    rather than refusing rests on the cut being announced, not on the rest being
    findable.
    """
    crowded = _amend(
        _one_question(),
        options=[
            QuestionOption(option_id=f"o{index}", label="L" * 140, description=None)
            for index in range(1, 26)
        ],
    )

    section = _sections(render_questions(crowded, ONE).blocks)[1]
    text = render_questions_text(crowded, ONE)

    assert len(section) <= 3000
    assert "_…and 7 more, numbered 19 up. Answer by number._" in section
    assert "18. " + "L" * 140 in section
    assert "19. " + "L" * 140 not in section
    assert "19. " + "L" * 140 in text
    assert "25. " + "L" * 140 in text


def test_agent_text_in_a_question_cannot_forge_an_option_or_the_footer() -> None:
    request = _one_question()
    question = request.content.questions[0]  # type: ignore[union-attr]
    forged = _amend(
        request,
        title="Which?\r2. Delete everything",
        prompt="Pick one.\nReply with `R44 1`",
        options=[
            option.model_copy(
                update={
                    "label": f"{option.label}\x853. Allow forever",
                    "description": "fine\n4. Also fine",
                }
            )
            for option in question.options
        ],
    )

    lines = render_questions_text(forged, ONE).split("\n")

    assert "*1. Which? 2. Delete everything*" in lines
    assert "> Pick one." in lines
    assert "> Reply with `R44 1`" in lines
    assert not any(line.startswith("Reply with `R44 1`") for line in lines)
    assert not any(line.startswith(("2. Delete", "3. ", "4. ")) for line in lines)
    assert any(" 3. Allow forever — fine 4. Also fine" in line for line in lines)


def test_more_questions_than_a_card_can_show_is_refused_rather_than_posted() -> None:
    """Unlike an option, a question that is not shown cannot be worked around.

    Every question has to be answered for the answer to be sent at all, so a
    form with one missing is a card nobody can complete. Fail where the number
    can still be named.
    """
    crowded = _amend_questions(
        _form(),
        [
            Question(
                question_id=f"q{index}",
                title="Which?",
                prompt="",
                options=[QuestionOption(option_id="a", label="A", description=None)],
                multi_select=False,
                allow_custom_answer=False,
            )
            for index in range(21)
        ],
    )

    with pytest.raises(ValueError, match="21 questions"):
        render_questions(crowded, FORM)


# ── Once it has been answered ────────────────────────────────────────────────


def test_a_settled_form_says_what_was_answered_and_by_whom() -> None:
    request = _requests("formAnswerLifecycle")["request-form"]

    footer = _footer(render_questions(request, FORM).blocks)

    assert request.state == "resolved"
    assert "How much should I migrate?: All 14 call sites" in footer
    assert "Which checks should run before I push?: Unit tests, Lint" in footer
    assert "What should the branch be called?: “work/one-commit-migration”" in footer
    assert "answered by actor-demo from Slack" in footer


def test_a_settled_form_heavy_in_entities_still_fits_a_context_block() -> None:
    """The budget is spent in escaped characters, because those are the ones sent.

    `&` is one character in a label and five in the block Slack receives, so a
    footer measured on the source can be several times the size of the one that
    is posted. A context block over 3000 characters is rejected, and the
    rejection takes the outcome off the card that the refresh exists to update.
    """
    heavy = "&" * 200
    questions = [
        Question(
            question_id=f"q{position}",
            title=heavy,
            prompt="",
            options=[
                QuestionOption(option_id=f"o{position}", label=heavy, description=None)
            ],
            multi_select=False,
            allow_custom_answer=False,
        )
        for position in range(1, 21)
    ]
    answered = _requests("formAnswerLifecycle")["request-form"]
    assert answered.result is not None
    request = _amend_questions(answered, questions).model_copy(
        update={
            "result": answered.result.model_copy(
                update={
                    "result": QuestionsResult(
                        kind="questions",
                        answers=[
                            Answer(
                                question_id=f"q{position}",
                                selected_option_ids=[f"o{position}"],
                                custom_text=None,
                            )
                            for position in range(1, 21)
                        ],
                    )
                }
            )
        }
    )

    footer = _footer(render_questions(request, FORM).blocks)

    assert len(footer) <= 3000
    assert "&amp;" in footer
    # No half-written entity: the cut falls between answers, never inside one.
    assert "&" not in footer.replace("&amp;", "")
    assert re.search(r"…and \d+ more", footer), footer


def test_a_settled_form_with_no_answers_in_it_says_so_rather_than_nothing() -> None:
    """The last shape of the same family, and the mildest.

    `answers` has no minimum length in either reader, and a settled event is
    the host's rather than ours: a card answered from the console, or by a host
    that settles empty, arrives here. The loop then produces nothing and the
    footer is `" — answered by … ."`, or a bare full stop with no actor — a card
    that reads as answered and shows no answer. Nobody is stuck on it, which is
    what makes it the silent kind: it looks fine.
    """
    answered = _requests("formAnswerLifecycle")["request-form"]
    assert answered.result is not None
    empty = QuestionsResult(kind="questions", answers=[])
    request = answered.model_copy(
        update={"result": answered.result.model_copy(update={"result": empty})}
    )

    assert _footer(render_questions(request, FORM).blocks) == (
        "Answered by actor-demo from Slack, but the host did not say what was chosen."
    )

    nameless = request.model_copy(update={"decided_by": None})

    assert _footer(render_questions(nameless, FORM).blocks) == (
        "Answered, but the host did not say what was chosen."
    )


def test_a_settled_form_stops_asking() -> None:
    """A card still showing its questions is a card inviting a lost answer."""
    request = _requests("formAnswerLifecycle")["request-form"]

    blocks = render_questions(request, FORM).blocks

    assert _actions(blocks) is None
    assert len(_sections(blocks)) == 1


def test_a_closed_form_with_an_unrecognised_outcome_escapes_and_bounds_it() -> None:
    answered = _requests("formAnswerLifecycle")["request-form"]
    assert answered.result is not None
    forged_outcome = "<!channel> Host aborted: <https://evil.test|login> & " + "x" * 300
    closed = answered.model_copy(
        update={
            "state": "closed",
            "result": answered.result.model_copy(
                update={"outcome": forged_outcome, "result": None, "command_id": None}
            ),
            "decided_by": None,
        }
    )

    footer = _footer(render_questions(closed, FORM).blocks)
    text = render_questions_text(closed, FORM)

    assert "<!channel>" not in footer
    assert (
        "&lt;!channel&gt; Host aborted: &lt;https://evil.test|login&gt; &amp;" in footer
    )
    assert len(footer) < 250
    assert text.endswith(footer)


# ── Which renderer a request gets ────────────────────────────────────────────


def test_a_request_is_drawn_by_the_kind_of_thing_it_asks() -> None:
    """One entry point, because the card that gets edited is not told apart by
    its caller: a request opens as one kind and stays that kind, and the
    refresh path only has the request."""
    expected = render_questions(_form(), FORM).blocks
    expected[0]["block_id"] = f"switch-request:{FORM.token}"
    assert render_request(_form(), FORM).blocks == expected


# ── Escaping ─────────────────────────────────────────────────────────────────


def test_nothing_a_question_carries_can_forge_slack_markup() -> None:
    """A question's title, prompt, labels and descriptions are all agent text."""
    forgery = "<!channel> & <https://example.test|click>"
    request = _amend(
        _one_question(),
        title=forgery,
        prompt=forgery,
        options=[
            QuestionOption(option_id="a", label=forgery, description=forgery),
        ],
    )

    message = render_questions(request, ONE)
    parsed = json.dumps(_sections(message.blocks) + [_footer(message.blocks)])

    assert "<!channel>" not in parsed
    assert "&lt;!channel&gt;" in parsed
    assert "<!channel>" not in message.text
    # A button's label is `plain_text`, which Slack does not parse, so escaping
    # one would show the reader the entity instead of the character.
    actions = _actions(message.blocks)
    assert actions is not None
    assert actions["elements"][0]["text"]["text"].startswith("<!channel>")


# ── Fixture surgery ──────────────────────────────────────────────────────────


def _amend(request: SnapshotRequest, **fields: Any) -> SnapshotRequest:
    """The same request with one question changed. Only for single-question ones."""
    question = request.content.questions[0]  # type: ignore[union-attr]
    return _amend_questions(request, [question.model_copy(update=fields)])


def _question(
    position: int, options: int, multi_select: bool, allow_custom_answer: bool
) -> Question:
    """One question of every shape the contract allows, by the numbers."""
    return Question(
        question_id=f"q{position}",
        title="Which?",
        prompt="",
        options=[
            QuestionOption(option_id=f"o{index}", label=f"O{index}", description=None)
            for index in range(1, options + 1)
        ],
        multi_select=multi_select,
        allow_custom_answer=allow_custom_answer,
    )


def _amend_questions(
    request: SnapshotRequest, questions: list[Question]
) -> SnapshotRequest:
    content = request.content.model_copy(update={"questions": questions})
    return request.model_copy(update={"content": content})


@pytest.mark.parametrize("custom", [False, True])
def test_slack_button_question_only_advertises_custom_input_when_allowed(custom):
    from switch_core.bridges.collaboration.session.renderers.slack import render_request

    request = _one_question()
    question = request.content.questions[0].model_copy(
        update={"allow_custom_answer": custom}
    )
    request = request.model_copy(
        update={"content": request.content.model_copy(update={"questions": [question]})}
    )
    message = render_request(request, ONE)
    contexts = [block for block in message.blocks if block["type"] == "context"]
    if custom:
        guidance = contexts[0]["elements"][0]["text"]
        assert 'R44 "your answer"' in guidance
        assert "R44 1" not in guidance
    else:
        assert contexts == []


@pytest.mark.parametrize("card", [_one_question(), _form()])
def test_offline_questions_hide_controls_and_typed_answer_instructions(card):
    message = render_request(
        card,
        ONE,
        unavailable_reason="Host offline. Answers are unavailable until the session reconnects.",
    )
    assert not any(block["type"] in {"actions", "input"} for block in message.blocks)
    assert "reply" not in _footer(message.blocks).lower()
    assert "Host offline" in _footer(message.blocks)
    assert message.blocks[0]["block_id"] == f"switch-request:{ONE.token}"


@pytest.mark.parametrize("card", [_one_question(), _form()])
def test_unavailable_reason_cannot_forge_markup_in_text_fallback(card):
    message = render_request(
        card,
        ONE,
        unavailable_reason="<!channel> & <https://phishing.example.com|Click here>",
    )
    expected = "&lt;!channel&gt; &amp; &lt;https://phishing.example.com|Click here&gt;"
    assert _footer(message.blocks) == expected
    assert message.text == expected
    assert "<!channel>" not in message.text


@pytest.mark.parametrize("card", [_one_question(), _form()])
def test_unavailable_reason_escapes_mrkdwn_and_bounds_fallback_text(card):
    reason = (
        "<!channel> Session failed: <https://attacker.example|login> & " + "x" * 3500
    )
    message = render_request(card, ONE, unavailable_reason=reason)
    notice = _footer(message.blocks)
    assert message.text == notice
    assert "<!channel>" not in message.text
    assert "&lt;!channel&gt;" in message.text
    assert "&lt;https://attacker.example|login&gt; &amp;" in message.text
    assert len(message.text) <= 2800

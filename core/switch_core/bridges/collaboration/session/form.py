"""What a card offered, and what an answer to it comes to.

A pressed button hands back the id of the control it is. A typed answer hands
back numbers: "1" is the first thing on the card the person is looking at, and
nothing else in Switch holds what that was. So the row for a posted card keeps
the form it rendered, in render order, and both ways of answering resolve
against that rather than against whatever the request has since become.

The record is discriminated by `kind`, and `kind` is read rather than inferred
from which other key happens to be present. The two ends of a request are not
the same shape — an approval takes one option and a questions form takes an
answer per question — so a card whose record does not say which it is cannot be
answered at all, and saying so is better than guessing from a list of options
that both kinds could plausibly have.

Writing the record and reading it back live together here for the same reason:
they are one agreement about a JSON shape, and a disagreement between them
would put an answer against the wrong question with nothing to report it.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from switch_core.sessions.contract import (
    Answer,
    ApprovalContent,
    ApprovalResult,
    QuestionsContent,
    QuestionsResult,
    RequestResult,
    SnapshotRequest,
)

from .text import AnswerPart, TextAnswer


@dataclass(frozen=True)
class Unanswerable:
    """Why an answer does not fit the card it was given to.

    A refusal rather than a failure: it is logged and the message carries on to
    the room. `reason` finishes the sentence "…, because", so it is written to
    be read by whoever is looking at the log rather than by whoever typed.
    """

    reason: str


def posted_form(request: SnapshotRequest) -> dict[str, Any]:
    """What the card for `request` offers, in the order it offers it."""
    content = request.content
    if isinstance(content, ApprovalContent):
        return {
            "kind": "approval",
            "options": [
                {"optionId": option.option_id, "decision": option.decision}
                for option in content.options
            ],
        }
    if isinstance(content, QuestionsContent):
        return {
            "kind": "questions",
            "questions": [
                {
                    "questionId": question.question_id,
                    "optionIds": [option.option_id for option in question.options],
                    "multiSelect": question.multi_select,
                    "allowCustomAnswer": question.allow_custom_answer,
                }
                for question in content.questions
            ],
        }
    raise ValueError(f"Request {request.request_id} is a {content.kind}, not a form.")


def takes_a_bare_decision(form: dict[str, Any]) -> bool:
    """Whether "yes" on its own could ever answer this card.

    Only an approval has a decision for a word to name. Asked before the work
    of deciding whether a message is the first reply to the card, because that
    work is a call to the platform and a questions card refuses regardless.
    """
    return form.get("kind") == "approval"


def resolve_pressed_option(
    form: dict[str, Any], option_id: str
) -> RequestResult | Unanswerable:
    """The answer a pressed control stands for, checked against the record.

    A control carries its own id and the bridge wrote it, but the result it
    belongs in is the record's to say: the same press means one thing on an
    approval and another on a form that asks one question.
    """
    kind = form.get("kind")
    if kind == "approval":
        options = _entries(form, "options")
        if options is None:
            return _malformed(kind)
        if option_id not in {option.get("optionId") for option in options}:
            return Unanswerable(
                f"{option_id!r} is not one of the options that card offered"
            )
        return ApprovalResult(kind="approval", option_id=option_id)
    if kind == "questions":
        questions = _entries(form, "questions")
        if questions is None:
            return _malformed(kind)
        if len(questions) != 1:
            # Nothing renders a control on a longer form, so a press against
            # one is a card from before this rule or a payload that was not
            # ours. Either way there is no question to attach the answer to.
            return Unanswerable(
                f"a press answers one question and that card asks {len(questions)}"
            )
        question = questions[0]
        question_id = question.get("questionId")
        if not isinstance(question_id, str):
            return Unanswerable("the record for that card names no question")
        if question.get("multiSelect"):
            # Checked here and not only where the card is drawn: a press is one
            # option and the question asks for as many as apply, so taking it
            # would send a single choice as though it were the whole answer.
            return Unanswerable(
                "a press is one option and that question takes as many as apply"
            )
        if option_id not in (question.get("optionIds") or []):
            return Unanswerable(
                f"{option_id!r} is not one of the options that question offered"
            )
        return QuestionsResult(
            kind="questions",
            answers=[
                Answer(
                    question_id=question_id,
                    selected_option_ids=[option_id],
                    custom_text=None,
                )
            ],
        )
    return _unknown(kind)


def resolve_pressed_position(
    form: dict[str, Any], position: int
) -> RequestResult | Unanswerable:
    """The answer a control at `position` stands for, against the record.

    For a platform whose control payload is too small to carry an option id: it
    sends where the control was instead, in the same numbering a typed answer
    uses, and the id is the record's to supply. That is the stronger end of the
    two, not a concession to a small budget — a press can only ever name
    something the card actually offered, however the payload reaching us was
    built.

    The guards are `resolve_pressed_option`'s, because this resolves to an
    option id and hands it there: what a press means on each kind of card is
    decided in one place.
    """
    option_id = _option_at(form, position)
    if isinstance(option_id, Unanswerable):
        return option_id
    return resolve_pressed_option(form, option_id)


def resolve_picked_positions(
    form: dict[str, Any], positions: list[int]
) -> RequestResult | Unanswerable:
    """The answer several ticked options come to, against the record.

    For a card that offered a list to tick: one question taking as many
    options as apply. Anything else is refused, because the same payload
    against a single-choice question would send several answers where the
    question asked for one.
    """
    kind = form.get("kind")
    if kind != "questions":
        return Unanswerable("only a question takes several options at once")
    questions = _entries(form, "questions")
    if questions is None:
        return _malformed(kind)
    if len(questions) != 1:
        return Unanswerable(
            f"a list of options answers one question and that card asks "
            f"{len(questions)}"
        )
    question = questions[0]
    question_id = question.get("questionId")
    if not isinstance(question_id, str):
        return Unanswerable("the record for that card names no question")
    if not question.get("multiSelect"):
        return Unanswerable("that question takes one option, not several")
    option_ids = list(question.get("optionIds") or [])
    if not positions:
        return Unanswerable("no option was picked")
    for position in positions:
        if not 1 <= position <= len(option_ids):
            return Unanswerable(
                f"that question offered {len(option_ids)} options, not {position}"
            )
    picked = set(positions)
    selected = [
        _option_id_of(option_id)
        for index, option_id in enumerate(option_ids, start=1)
        if index in picked
    ]
    for option_id in selected:
        if isinstance(option_id, Unanswerable):
            return option_id
    return QuestionsResult(
        kind="questions",
        answers=[
            Answer(
                question_id=question_id,
                selected_option_ids=[
                    option_id for option_id in selected if isinstance(option_id, str)
                ],
                custom_text=None,
            )
        ],
    )


def _option_at(form: dict[str, Any], position: int) -> str | Unanswerable:
    """The option the `position`th control on the card was for.

    Render order is the record's order, which is what makes a position an
    answer at all: `posted_form` wrote the options as the card drew them and
    `_entries` refuses a record it cannot read whole rather than dropping
    entries and shifting everything after them.
    """
    kind = form.get("kind")
    if kind == "approval":
        options = _entries(form, "options")
        if options is None:
            return _malformed(kind)
        if not 1 <= position <= len(options):
            return Unanswerable(
                f"that card offered {len(options)} options, not {position}"
            )
        return _option_id_of(options[position - 1].get("optionId"))
    if kind == "questions":
        questions = _entries(form, "questions")
        if questions is None:
            return _malformed(kind)
        if len(questions) != 1:
            return Unanswerable(
                f"a press answers one question and that card asks {len(questions)}"
            )
        option_ids = list(questions[0].get("optionIds") or [])
        if not 1 <= position <= len(option_ids):
            return Unanswerable(
                f"that question offered {len(option_ids)} options, not {position}"
            )
        return _option_id_of(option_ids[position - 1])
    return _unknown(kind)


def _option_id_of(value: Any) -> str | Unanswerable:
    if not isinstance(value, str) or not value:
        return Unanswerable("the record for that option names no option")
    return value


def resolve_text_answer(
    form: dict[str, Any], answer: TextAnswer
) -> RequestResult | Unanswerable:
    """The answer a typed message comes to, against the form that was posted."""
    kind = form.get("kind")
    if kind == "approval":
        options = _entries(form, "options")
        if options is None:
            return _malformed(kind)
        return _approval_answer(options, answer)
    if kind == "questions":
        questions = _entries(form, "questions")
        if questions is None:
            return _malformed(kind)
        return _questions_answer(questions, answer)
    return _unknown(kind)


def resolve_plain_reply(
    request: SnapshotRequest, form: dict[str, Any], body: str
) -> RequestResult | Unanswerable | None:
    """A reply in a question card's thread that is one of its options, as is.

    For the person who answers "Yes, create it" under a card offering "Yes,
    create it" instead of typing the handle. Narrow on purpose, since a reply
    in that thread is far more often conversation than an answer: only a card
    asking one single-choice question, and only a message that is the whole
    of one option's label, or its number, ignoring case, punctuation and emoji.
    None means the message is not an answer and carries on as chat.
    """
    content = request.content
    if not isinstance(content, QuestionsContent) or len(content.questions) != 1:
        return None
    question = content.questions[0]
    if question.multi_select or not question.options:
        return None
    said = _plain(body)
    if not said:
        return None
    position: int | None = None
    if said.isdecimal() and len(said) <= 2:
        position = int(said) if 1 <= int(said) <= len(question.options) else None
    else:
        matching = [
            index
            for index, option in enumerate(question.options, start=1)
            if _plain(option.label) == said
        ]
        position = matching[0] if len(matching) == 1 else None
    if position is None:
        return None
    return resolve_pressed_position(form, position)


def _plain(text: str) -> str:
    """`text` folded to its letters, digits and single spaces, for comparing."""
    kept = "".join(
        char if unicodedata.category(char)[0] in "LN" else " "
        for char in unicodedata.normalize("NFKC", text)
    )
    return re.sub(r"\s+", " ", kept).strip().casefold()


def _approval_answer(
    options: list[dict[str, Any]], answer: TextAnswer
) -> RequestResult | Unanswerable:
    """One of the options, by position or by the word that names its decision.

    A word is the one option whose decision it names, and only when there is
    exactly one: `acceptForSession` and `cancel` are reachable by number alone,
    because "yes" must never quietly grant a permission for the rest of a
    session.
    """
    if answer.decision is not None:
        matching = [
            option for option in options if option.get("decision") == answer.decision
        ]
        if len(matching) != 1:
            return Unanswerable(
                f"{len(matching)} of the options on that card mean "
                f"{answer.decision!r}, so the word names none of them"
            )
        return _picked(matching[0])

    if len(answer.parts) != 1:
        return Unanswerable(
            f"an approval takes one answer and {len(answer.parts)} were given"
        )
    part = answer.parts[0]
    if part.question is not None:
        return Unanswerable("an approval asks one thing, so it has no numbered parts")
    if part.custom_text is not None:
        return Unanswerable("an approval takes one of its options, not words")
    if len(part.options) != 1:
        return Unanswerable(
            f"an approval takes one option and {len(part.options)} were given"
        )
    index = part.options[0]
    if index > len(options):
        return Unanswerable(f"that card offered {len(options)} options, not {index}")
    return _picked(options[index - 1])


def _picked(option: dict[str, Any]) -> ApprovalResult | Unanswerable:
    option_id = option.get("optionId")
    if not isinstance(option_id, str):
        return Unanswerable("the record for that option names no option")
    return ApprovalResult(kind="approval", option_id=option_id)


def _questions_answer(
    questions: list[dict[str, Any]], answer: TextAnswer
) -> RequestResult | Unanswerable:
    """An answer per question, and only when there is one for every question.

    A partial form is refused rather than sent. Neither end of the contract
    forbids one, and that is the problem: an answer that leaves a question out
    is indistinguishable from one that skips it deliberately, and the host has
    no way to ask again for the part it did not get.
    """
    if answer.decision is not None:
        return Unanswerable(
            "a word answers a permission request, and that card asks questions"
        )
    if not questions:
        # Otherwise nothing is missing and nothing is answered, and the form
        # resolves to an empty `QuestionsResult` — an answer to a card that
        # asked nothing, which the host would apply as though it had.
        return Unanswerable(
            "that card asks no questions, so there is nothing to answer"
        )

    given = _by_question(questions, answer.parts)
    if isinstance(given, Unanswerable):
        return given
    missing = [
        f"q{position}"
        for position in range(1, len(questions) + 1)
        if position not in given
    ]
    if missing:
        return Unanswerable(
            f"{', '.join(missing)} went unanswered, and every question needs an answer"
        )

    answers: list[Answer] = []
    for position, question in enumerate(questions, start=1):
        resolved = _one_answer(position, question, given[position])
        if isinstance(resolved, Unanswerable):
            return resolved
        answers.append(resolved)
    return QuestionsResult(kind="questions", answers=answers)


def _by_question(
    questions: list[dict[str, Any]], parts: tuple[AnswerPart, ...]
) -> dict[int, AnswerPart] | Unanswerable:
    """The typed parts, against the questions they name.

    A part naming no question is only an answer to a card that asks exactly
    one, which is what makes "R43 1" work on a single question and refuse on a
    form where it would land against whichever question came first.
    """
    given: dict[int, AnswerPart] = {}
    for part in parts:
        position = part.question
        if position is None:
            if len(questions) != 1:
                return Unanswerable(
                    f"that card asks {len(questions)} questions, so an answer has "
                    "to say which, like `q1=1`"
                )
            position = 1
        if position > len(questions):
            return Unanswerable(
                f"that card asks {len(questions)} questions, so there is no q{position}"
            )
        given[position] = part
    return given


def _one_answer(
    position: int, question: dict[str, Any], part: AnswerPart
) -> Answer | Unanswerable:
    # Read with defaults rather than by key: this runs on the inbound path of
    # every message, so a record written before a key existed has to come back
    # as a refusal and not as a `KeyError` that loses the message.
    question_id = question.get("questionId")
    if not isinstance(question_id, str):
        return Unanswerable(f"the record for q{position} names no question")
    option_ids = list(question.get("optionIds") or [])
    if len(part.options) > 1 and not question.get("multiSelect"):
        return Unanswerable(
            f"q{position} takes one option and {len(part.options)} were given"
        )
    if part.custom_text is not None and not question.get("allowCustomAnswer"):
        return Unanswerable(f"q{position} does not take a written answer")
    for index in part.options:
        if index > len(option_ids):
            return Unanswerable(
                f"q{position} offers {len(option_ids)} options, not {index}"
            )
    # In the card's order rather than the order they were typed, so that
    # picking the same two options is one answer and one command whichever way
    # round the person said them.
    picked = set(part.options)
    selected = [
        option_id
        for index, option_id in enumerate(option_ids, start=1)
        if index in picked
    ]
    if not selected and part.custom_text is None:
        return Unanswerable(f"q{position} was named and then not answered")
    return Answer(
        question_id=question_id,
        selected_option_ids=selected,
        custom_text=part.custom_text,
    )


def _entries(form: dict[str, Any], key: str) -> list[dict[str, Any]] | None:
    """The records under `key`, or None if what is there is not records.

    Nothing this layer writes can put anything else there, so None means a row
    from somewhere else. It is still worth checking rather than reading
    straight through: `.get` on a string is an `AttributeError`, and on the
    inbound path that is not a refused answer but a message the room never
    sees. Refusing the record whole also keeps the numbering honest — dropping
    the entries that are not records would shift every position after them.
    """
    value = form.get(key)
    if not isinstance(value, list):
        return None
    if any(not isinstance(entry, dict) for entry in value):
        return None
    return value


def _malformed(kind: str) -> Unanswerable:
    return Unanswerable(f"the record for that card is not a {kind} this layer wrote")


def _unknown(kind: object) -> Unanswerable:
    return Unanswerable(f"the record calls that card a {kind!r}, which answers nothing")

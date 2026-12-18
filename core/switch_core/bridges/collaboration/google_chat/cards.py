from __future__ import annotations

import html
from typing import Any

from switch_core.bridges.collaboration.adapter import RequestCard, TurnActivity
from switch_core.bridges.collaboration.models import DirectPrompt, readable_size
from switch_core.bridges.collaboration.session.renderers import (
    INTERRUPT_ACTION,
    PICKS_ACTION,
    example_value,
    offered_controls,
    offered_picks,
    position_action,
    turn_state,
    unanswerable,
)
from switch_core.bridges.collaboration.session.renderers.neutral import (
    turn_summary,
)
from switch_core.sessions.contract import (
    ApprovalContent,
    ApprovalResult,
    Question,
    QuestionsContent,
)


def _shown_as_written(text: str) -> str:
    """Text for a card field, which Chat reads as HTML: escaped, so what a
    host or an agent wrote is shown as it wrote it and can draw no link, tag
    or formatting of its own. The card's own emphasis is added around it."""
    return html.escape(text, quote=False)


# The control that sends a card's inputs when one press or one list of ticks
# cannot answer it: a written answer, or more than one question. Core has no
# press for that, so the consumer reads the inputs back and hands them on as
# the answer typed in words (`session/text.py`).
FORM_ACTION = "switch:request-form"

# The longest written answer a card input takes: a typed answer is refused
# past 500 characters in all, and the handle and the other parts need room.
WRITTEN_ANSWER_LIMIT = 300


def options_input(position: int) -> str:
    """The name of the input holding what was picked for question `position`."""
    return f"q{position}_options"


def written_input(position: int) -> str:
    """The name of the input holding what was written for question `position`."""
    return f"q{position}_text"


def _plain_label(text: str) -> str:
    """Text for a field Chat documents as plain, shown as written whether or
    not it reads markup there: a zero-width space after `<` and `&` keeps
    either from opening a tag or an entity and is not seen."""
    return text.replace("<", "<\u200b").replace("&", "&\u200b")


def _press(token: str, action_id: str, **more: str) -> dict[str, Any]:
    return {
        "action": {
            "function": "card_action",
            "parameters": [
                {"key": "token", "value": token},
                {"key": "action_id", "value": action_id},
                *({"key": key, "value": value} for key, value in more.items()),
            ],
        }
    }


def _question_inputs(position: int, question: Question) -> list[dict[str, Any]]:
    """The inputs that answer one question: its options to pick from, numbered
    as a typed answer names them, and a box for a written answer where the
    question takes one."""
    inputs: list[dict[str, Any]] = []
    if question.options:
        inputs.append(
            {
                "selectionInput": {
                    "name": options_input(position),
                    "label": (
                        "Pick any that apply" if question.multi_select else "Pick one"
                    ),
                    "type": "CHECK_BOX" if question.multi_select else "RADIO_BUTTON",
                    "items": [
                        {
                            "text": f"{number}. {_plain_label(option.label)}",
                            "value": str(number),
                            "selected": False,
                        }
                        for number, option in enumerate(question.options, start=1)
                    ],
                }
            }
        )
    if question.allow_custom_answer:
        inputs.append(
            {
                "textInput": {
                    "name": written_input(position),
                    "label": "Your answer",
                    "type": "MULTIPLE_LINE",
                    "validation": {"characterLimit": WRITTEN_ANSWER_LIMIT},
                }
            }
        )
    return inputs


def _answer_controls(card: RequestCard) -> list[dict[str, Any]]:
    """What an open question card is answered with.

    One question with one choice to make is a button per option. One question
    taking several options is a list to tick and a button that sends the
    ticks. Anything else, a written answer or several questions, is inputs
    per question and one button that sends them all. The last line says how
    to answer in words instead, which always works.
    """
    request = card.request
    content = request.content
    assert isinstance(content, QuestionsContent)
    token, handle = card.reference.token, card.reference.handle
    questions = content.questions
    widgets: list[dict[str, Any]] = []
    only = questions[0] if len(questions) == 1 else None
    presses = offered_controls(request)
    if only is not None and presses and not only.allow_custom_answer:
        buttons = [
            {
                "text": control.label,
                "onClick": _press(token, position_action(control.position)),
            }
            for control in presses
        ]
    else:
        ticks = offered_picks(request)
        send = FORM_ACTION
        if only is not None:
            widgets.extend(_question_inputs(1, only))
            if ticks and not only.allow_custom_answer:
                send = PICKS_ACTION
        buttons = [{"text": "Submit", "onClick": _press(token, send, handle=handle)}]
    widgets.append({"buttonList": {"buttons": buttons}})
    values = [example_value(question) for question in questions]
    example = (
        values[0]
        if only is not None
        else "; ".join(f"q{n}={value}" for n, value in enumerate(values, start=1))
    )
    widgets.append(
        {
            "textParagraph": {
                "text": (
                    "<i>Or reply in this thread, mentioning the Switch app "
                    "first in a space: "
                    f"<b>{_shown_as_written(f'{handle} {example}')}</b></i>"
                )
            }
        }
    )
    return widgets


def render_turn_activity_card(
    activity: TurnActivity,
    agent_label: str,
    *,
    avatar_url: str | None = None,
) -> dict[str, Any]:
    """Render a TurnActivity into a Google Chat Card v2 structure."""
    state_str = turn_state(
        activity.items,
        activity.turn,
        tool_detail=False,
        elapsed_seconds=activity.elapsed_seconds,
        running_clock="exact",
    )
    summary_text = turn_summary(
        activity.items,
        activity.turn,
        escape=_shown_as_written,
        limit=500,
    )

    header: dict[str, Any] = {
        "title": agent_label,
        "subtitle": state_str,
    }
    if avatar_url:
        header["imageUrl"] = avatar_url
        header["imageType"] = "CIRCLE"

    widgets: list[dict[str, Any]] = [
        {"textParagraph": {"text": summary_text or _shown_as_written(state_str)}}
    ]

    # If turn is running, provide interrupt/stop button
    if activity.turn.status == "running":
        widgets.append(
            {
                "buttonList": {
                    "buttons": [
                        {
                            "text": "Stop",
                            "color": {
                                "red": 0.8,
                                "green": 0.2,
                                "blue": 0.2,
                                "alpha": 1.0,
                            },
                            "onClick": {
                                "action": {
                                    "function": "card_action",
                                    "parameters": [
                                        {
                                            "key": "token",
                                            "value": activity.turn.turn_id,
                                        },
                                        {"key": "action_id", "value": INTERRUPT_ACTION},
                                    ],
                                }
                            },
                        }
                    ]
                }
            }
        )

    card_body = {
        "header": header,
        "sections": [{"widgets": widgets}],
    }
    return {
        "cardId": f"turn-{activity.turn.turn_id}",
        "card": card_body,
    }


def render_request_card(
    card: RequestCard,
    agent_label: str,
    *,
    avatar_url: str | None = None,
    responder_name: str | None = None,
) -> dict[str, Any]:
    """Render a RequestCard (Approval or Questions) into a Google Chat Card v2 structure.

    `responder_name` is the name Chat shows whoever answered by. A card
    resolves no mention and their `users/…` id tells a reader nothing, so
    without a name the outcome names nobody.
    """
    req = card.request
    token = card.reference.token
    content = req.content

    header: dict[str, Any] = {
        "title": agent_label,
        "subtitle": getattr(content, "title", "Request for Decision"),
    }
    if avatar_url:
        header["imageUrl"] = avatar_url
        header["imageType"] = "CIRCLE"

    widgets: list[dict[str, Any]] = []

    # Detail / prompt text
    if isinstance(content, ApprovalContent):
        detail = content.detail or content.title
        widgets.append({"textParagraph": {"text": _shown_as_written(detail)}})

        # If open, show interactive buttons
        if req.state == "open" and not req.result:
            buttons: list[dict[str, Any]] = []
            for idx, opt in enumerate(content.options):
                is_deny = (
                    opt.decision in ("decline", "cancel")
                    or "deny" in opt.label.lower()
                    or "reject" in opt.label.lower()
                )
                color = (
                    {"red": 0.8, "green": 0.2, "blue": 0.2, "alpha": 1.0}
                    if is_deny
                    else {"red": 0.1, "green": 0.6, "blue": 0.2, "alpha": 1.0}
                )
                buttons.append(
                    {
                        "text": opt.label,
                        "color": color,
                        "onClick": {
                            "action": {
                                "function": "card_action",
                                "parameters": [
                                    {"key": "token", "value": token},
                                    {
                                        "key": "action_id",
                                        "value": position_action(idx + 1),
                                    },
                                    {"key": "option_id", "value": opt.option_id},
                                ],
                            }
                        },
                    }
                )
            if buttons:
                widgets.append({"buttonList": {"buttons": buttons}})
        else:
            # Settled outcome
            outcome_text = "Resolved"
            if req.result and isinstance(req.result.result, ApprovalResult):
                selected_id = req.result.result.option_id
                for opt in content.options:
                    if opt.option_id == selected_id:
                        outcome_text = f"Decided: {opt.label}"
                        break
            elif req.state in ("resolved", "closed"):
                outcome_text = "Decision recorded"
            if responder_name:
                outcome_text += f" by {responder_name}"
            widgets.append(
                {"textParagraph": {"text": f"<b>{_shown_as_written(outcome_text)}</b>"}}
            )

    elif isinstance(content, QuestionsContent):
        is_open = req.state == "open" and not req.result
        several = len(content.questions) > 1
        stuck = unanswerable(content.questions)
        for position, q in enumerate(content.questions, start=1):
            number = f"{position}. " if several else ""
            widgets.append(
                {
                    "textParagraph": {
                        "text": (
                            f"<b>{number}{_shown_as_written(q.title)}</b>\n"
                            f"{_shown_as_written(q.prompt)}"
                        )
                    }
                }
            )
            if is_open and several and stuck is None:
                widgets.extend(_question_inputs(position, q))
        if not is_open:
            settled = "Answers submitted"
            if responder_name:
                settled += f" by {responder_name}"
            widgets.append(
                {"textParagraph": {"text": f"<b>{_shown_as_written(settled)}.</b>"}}
            )
        elif stuck is not None:
            widgets.append(
                {"textParagraph": {"text": f"<i>{_shown_as_written(stuck)}</i>"}}
            )
        else:
            widgets.extend(_answer_controls(card))

    card_body = {
        "header": header,
        "sections": [{"widgets": widgets}],
    }
    return {
        "cardId": f"req-{req.request_id}",
        "card": card_body,
    }


def render_prompt_buttons(prompt: DirectPrompt) -> dict[str, Any]:
    """A direct prompt's buttons, as a card that holds nothing else: the
    words go in the message's own text, where Chat formats them.

    A press reads back as an option's does, the prompt's token and the
    button's position. The last, `Not me`, is red, as the other platforms
    draw it.
    """
    buttons: list[dict[str, Any]] = []
    for position, label in enumerate(prompt.labels, start=1):
        button: dict[str, Any] = {
            "text": label,
            "onClick": {
                "action": {
                    "function": "card_action",
                    "parameters": [
                        {"key": "token", "value": prompt.token},
                        {"key": "action_id", "value": position_action(position)},
                    ],
                }
            },
        }
        if position == len(prompt.labels):
            button["color"] = {"red": 0.8, "green": 0.2, "blue": 0.2, "alpha": 1.0}
        buttons.append(button)
    return {
        "cardId": "direct-prompt",
        "card": {"sections": [{"widgets": [{"buttonList": {"buttons": buttons}}]}]},
    }


def render_files_card(
    files: list[tuple[str, int | None]], room_link: str
) -> dict[str, Any]:
    """The files an agent sent that Chat did not get, each by name with its
    size where one is known, and a button that opens their Switch room."""
    widgets: list[dict[str, Any]] = []
    for name, size in files:
        entry: dict[str, Any] = {"text": _shown_as_written(name)}
        if size is not None:
            entry["bottomLabel"] = readable_size(size)
        widgets.append({"decoratedText": entry})
    widgets.append(
        {
            "buttonList": {
                "buttons": [
                    {
                        "text": "Open in Switch",
                        "onClick": {"openLink": {"url": room_link}},
                    }
                ]
            }
        }
    )
    return {"cardId": "files", "card": {"sections": [{"widgets": widgets}]}}

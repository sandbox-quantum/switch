from __future__ import annotations

import html
from typing import Any

from switch_core.bridges.collaboration.adapter import RequestCard, TurnActivity
from switch_core.bridges.collaboration.models import DirectPrompt
from switch_core.bridges.collaboration.session.renderers import (
    INTERRUPT_ACTION,
    position_action,
    turn_state,
)
from switch_core.bridges.collaboration.session.renderers.neutral import (
    turn_summary,
)
from switch_core.sessions.contract import (
    ApprovalContent,
    ApprovalResult,
    QuestionsContent,
)


def _shown_as_written(text: str) -> str:
    """Text for a card field, which Chat reads as HTML: escaped, so what a
    host or an agent wrote is shown as it wrote it and can draw no link, tag
    or formatting of its own. The card's own emphasis is added around it."""
    return html.escape(text, quote=False)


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
        for q in content.questions:
            widgets.append(
                {
                    "textParagraph": {
                        "text": (
                            f"<b>{_shown_as_written(q.title)}</b>\n"
                            f"{_shown_as_written(q.prompt)}"
                        )
                    }
                }
            )
            if q.options and req.state == "open" and not req.result:
                q_buttons: list[dict[str, Any]] = []
                for idx, q_opt in enumerate(q.options):
                    q_buttons.append(
                        {
                            "text": q_opt.label,
                            "onClick": {
                                "action": {
                                    "function": "card_action",
                                    "parameters": [
                                        {"key": "token", "value": token},
                                        {
                                            "key": "action_id",
                                            "value": position_action(idx + 1),
                                        },
                                        {"key": "question_id", "value": q.question_id},
                                        {"key": "option_id", "value": q_opt.option_id},
                                    ],
                                }
                            },
                        }
                    )
                if q_buttons:
                    widgets.append({"buttonList": {"buttons": q_buttons}})
            elif q.allow_custom_answer or not q.options:
                widgets.append(
                    {
                        "textParagraph": {
                            "text": (
                                "<i>Free-text answer: Please reply in this thread "
                                f"with <b>{_shown_as_written(card.reference.handle)}"
                                " &lt;your answer&gt;</b></i>"
                            )
                        }
                    }
                )

        if req.state != "open" or req.result:
            widgets.append({"textParagraph": {"text": "<b>Answers submitted.</b>"}})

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

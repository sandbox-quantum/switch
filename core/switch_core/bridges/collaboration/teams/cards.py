from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from switch_core.bridges.collaboration.adapter import AgentRendering
from switch_core.bridges.collaboration.session.renderers import (
    INTERRUPT_ACTION,
    INTERRUPT_LABEL,
    Control,
    position_action,
)
from switch_core.invite_offers import INVITE_ACTION, InviteOffer
from switch_core.ui_spec import (
    UI_ACTION_PREFIX,
    ActionsProps,
    ButtonProps,
    CardProps,
    ChartProps,
    DividerProps,
    FieldProps,
    FieldsProps,
    ImageProps,
    LinkButtonProps,
    PieChart,
    TableProps,
    TextProps,
    UISpec,
    button_action,
)

ADAPTIVE_CARD_CONTENT_TYPE = "application/vnd.microsoft.card.adaptive"

# What a press on a Switch control calls itself. Teams hands the verb back
# untouched, so it is the first thing a press is checked against: an action
# from some other app's card is not one this bridge has any business reading.
ANSWER_VERB = "switch/answerRequest"

# And what a press on a status card's stop control calls itself. Its own verb
# rather than a field inside the answer's, because the verb is what a press is
# recognised by: two controls that arrive under one name have to be told apart
# by the shape of what they carry, and that is a reading this would rather not
# have to get right.
INTERRUPT_VERB = "switch/interruptTurn"

# And what a press on a button of an agent's card (`ui_spec`) calls itself.
CARD_BUTTON_VERB = "switch/cardButton"

# And what a press on an Invite button under one of Switch's own notices
# (`invite_offers`) calls itself.
INVITE_VERB = "switch/inviteAgent"

# Where the press carries what it is answering. Nested under one key because
# Teams merges a card's input values into the same object, and a flat name is a
# collision waiting for the first card here to grow an input.
_ANSWER_DATA = "switchAnswer"

# And where a stop press carries the turn it ends. Nested for the same reason,
# under a key of its own so neither control can read the other's data even if
# a client sent the wrong verb with it.
_INTERRUPT_DATA = "switchInterrupt"

# And where a card button carries its action id and value, nested likewise.
_CARD_BUTTON_DATA = "switchCard"

# And where an Invite button carries the agent it invites, nested likewise.
_INVITE_DATA = "switchInvite"

# The schema version a card declares once it has something to press.
# Action.Execute — the only card action that reaches a bot with a reply the
# presser alone sees — arrived in 1.4, so this is a version above what the
# action itself requires; lowering it would widen the set of clients that can
# render the card, which is a question for a real client rather than for the
# schema. A card with nothing to press stays at 1.4: a client too old for the
# declared version falls back to `fallbackText` for the whole card, which is a
# cost worth paying only where there is something to gain.
_ACTION_VERSION = "1.5"
_BASE_VERSION = "1.4"

# The elements a fold is made of. Named rather than generated because the
# buttons and the container have to refer to each other by id, and all three
# live in one card at a time: a Switch card carries at most one turn.
_DETAIL_ID = "switchActivityDetail"
_SHOW_ID = "switchActivityShow"
_HIDE_ID = "switchActivityHide"
_SHOW_TITLE = "Show activity"
_HIDE_TITLE = "Hide activity"

# How much of an option's label a button shows. Not a documented Teams limit —
# it is where a row of buttons stops being readable. Safe to impose because the
# body above lists every option in full, so the button only has to say which.
_MAX_ACTION_TITLE = 60

# A line markdown would set as a list item: a bullet or a number, indented by
# less than the four spaces that would make it a code block instead.
_LIST_ITEM = re.compile(r"^ {0,3}(?:[-*+]|\d+[.)]) ")

# A TextBlock costs roughly this much JSON around whatever line it carries,
# measured the way Teams measures an activity — its keys are ASCII, so UTF-16
# counts each of them twice.
_BLOCK_OVERHEAD = 140

# What all that structure may add up to. The connector refuses an activity over
# 64 KiB on the same metric, and a body split a line to a block spends the
# budget on punctuation: a thousand characters written as five hundred short
# lines cost seventy kilobytes of braces to say. Past this the body is set as
# one block again, so a long message is judged on its own length rather than on
# the shape it was drawn in.
_BLOCK_BUDGET = 8 * 1024


def body_blocks(body: str) -> list[dict[str, Any]]:
    """A message body as consecutive TextBlocks, a line to a block.

    One TextBlock renders markdown, where a lone newline is whitespace: a
    heading and the line under it arrive as one run-on sentence. Doubling the
    newline gives the break back but pays a full paragraph gap for it, so a
    six-line card is read as six paragraphs. Separate blocks give the break
    back and let `spacing` say what kind of break it is — `None` for a line
    that simply follows the one above, `Small` where the body itself left a
    blank line.

    Consecutive list items stay in one block, so they render as one list with
    its numbering intact rather than as several lists of one item each.
    Markdown already keeps those on their own lines.

    A body with more lines than `_BLOCK_BUDGET` pays for is set as a single
    block with its breaks doubled instead. Every line survives, in order; what
    changes is that each gets a paragraph's gap rather than a line's. That is
    worth it against the alternative, which is the whole message refused for
    being made of too many short lines.
    """
    runs: list[tuple[str, list[str]]] = []
    # The first block sits against the card header, which is a gap of its own.
    gap = True
    for line in body.split("\n"):
        if not line.strip():
            gap = True
            continue
        if (
            not gap
            and runs
            and _LIST_ITEM.match(line)
            and _LIST_ITEM.match(runs[-1][1][-1])
        ):
            runs[-1][1].append(line)
            continue
        runs.append(("Small" if gap else "None", [line]))
        gap = False
    if len(runs) * _BLOCK_OVERHEAD > _BLOCK_BUDGET:
        return [
            {
                "type": "TextBlock",
                "text": "\n\n".join("\n".join(lines) for _, lines in runs),
                "wrap": True,
                "spacing": "None",
            }
        ]
    return [
        {
            "type": "TextBlock",
            "text": "\n".join(lines),
            "wrap": True,
            "spacing": spacing,
        }
        for spacing, lines in runs
    ]


def answer_actions(token: str, controls: list[Control]) -> list[dict[str, Any]]:
    """A card's options as `Action.Execute` buttons, in the order they are drawn.

    What travels in the press is the card's opaque token and the number beside
    the option in the body — never the option's own id, its label, or anything
    about who may press it. The number is what a typed answer names too, so the
    two ways of answering mean the same thing by the same word, and both are
    resolved against the record rather than trusted.

    Wrapped in an `ActionSet` because Teams clients that predate the universal
    action model only honour an action's fallback inside one. `drop` is that
    fallback: the body lists every option and says how to type an answer, so a
    client with no button still has a card it can act on.
    """
    return [
        {
            "type": "ActionSet",
            "spacing": "Medium",
            "actions": [
                {
                    "type": "Action.Execute",
                    "title": _action_title(control),
                    "verb": ANSWER_VERB,
                    "data": {
                        _ANSWER_DATA: {
                            "token": token,
                            "position": control.position,
                        }
                    },
                    "fallback": "drop",
                }
                for control in controls
            ],
        }
    ]


def interrupt_action(turn_id: str) -> list[dict[str, Any]]:
    """A status card's stop control, as the one button it carries.

    The turn travels in the press because the card cannot supply it: a queued
    turn's status offers to stop the running turn in front of it, so the turn
    the button ends is not the turn the card is about. Teams puts no limit on
    what an action's data may carry — unlike Telegram's 64 bytes and Discord's
    100 characters — so the id goes whole and the card's own size, which the
    connector measures on the serialised activity, is the only budget it
    spends.

    `destructive` rather than the default, because stopping work is the one
    thing on any Switch card that cannot be undone by pressing something else.
    `drop` for the fallback, in an `ActionSet` so a client that predates the
    universal action model honours it: a reader whose client cannot run the
    button still has `!interrupt`, and the card says so.
    """
    return [
        {
            "type": "ActionSet",
            "spacing": "Medium",
            "actions": [
                {
                    "type": "Action.Execute",
                    "title": INTERRUPT_LABEL,
                    "style": "destructive",
                    "verb": INTERRUPT_VERB,
                    "data": {_INTERRUPT_DATA: {"turn": turn_id}},
                    "fallback": "drop",
                }
            ],
        }
    ]


def invite_card(offers: Sequence[InviteOffer], lines: Sequence[str]) -> dict[str, Any]:
    """The card under one of Switch's notices: an Invite button for each offer
    still open, and under them a line for each one already taken.

    The notice is not in the card. It stays the activity's own text, drawn the
    way every notice Switch posts is, so a notice with buttons reads like one
    without and the card holds only what a press changes. `lines` arrive
    escaped for a TextBlock.

    `Action.Execute` for the reason every Switch button here is one: a press
    reaches the bot with a reply the presser alone sees, which is where a
    refusal is told. `drop` for the fallback, inside an `ActionSet`, so a
    client too old to run one keeps the notice, which says how to invite by
    typing.
    """
    body: list[dict[str, Any]] = []
    if offers:
        body.append(
            {
                "type": "ActionSet",
                "actions": [
                    {
                        "type": "Action.Execute",
                        "title": offer.button_label,
                        "verb": INVITE_VERB,
                        "data": {_INVITE_DATA: {"agent": offer.agent_id}},
                        "fallback": "drop",
                    }
                    for offer in offers
                ],
            }
        )
    body.extend(
        {"type": "TextBlock", "text": line, "wrap": True, "isSubtle": True}
        for line in lines
    )
    return {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": _schema_version(body),
        "fallbackText": "\n".join([*lines, *(offer.button_label for offer in offers)]),
        "body": body,
    }


def _action_title(control: Control) -> str:
    """What the button says: the option's number, and as much of it as fits.

    Numbered because the body numbers it, and a reader looking at "2." in the
    text and "Decline" on a button should not have to work out that they are
    the same choice.
    """
    label = control.label.strip() or f"Option {control.position}"
    room = _MAX_ACTION_TITLE - len(f"{control.position}. ")
    if len(label) > room:
        label = label[: room - 1].rstrip() + "…"
    return f"{control.position}. {label}"


def activity_detail(log: str) -> list[dict[str, Any]]:
    """A turn's activity, folded away under its status with a button to open.

    `Action.ToggleVisibility` is drawn entirely by the reader's own client:
    nothing reaches Switch when it is pressed, so opening the log is local to
    whoever opened it and changes nothing for anyone else reading the same
    message. That is the whole reason to prefer it here — the alternative, a
    button that asks the bot for the log, either rewrites the card everyone can
    see or needs a private reply channel this platform only offers off a
    universal action.

    It costs no schema version either. Hiding and showing elements predates the
    base version by two releases, so a card that only folds still draws on a
    client too old for `Action.Execute`.

    Three elements, because an Adaptive Card action's title is fixed: the open
    button hides itself and reveals the log and the close button, and the close
    button puts all three back. A reader therefore always sees exactly one of
    them, saying what pressing it will do.
    """
    return [
        {
            "type": "ActionSet",
            "id": _SHOW_ID,
            "spacing": "Small",
            "actions": [
                {
                    "type": "Action.ToggleVisibility",
                    "title": _SHOW_TITLE,
                    "targetElements": [
                        {"elementId": _SHOW_ID, "isVisible": False},
                        {"elementId": _DETAIL_ID, "isVisible": True},
                        {"elementId": _HIDE_ID, "isVisible": True},
                    ],
                }
            ],
        },
        {
            "type": "Container",
            "id": _DETAIL_ID,
            "isVisible": False,
            "spacing": "Small",
            "style": "emphasis",
            "items": body_blocks(log),
        },
        {
            "type": "ActionSet",
            "id": _HIDE_ID,
            "isVisible": False,
            "spacing": "Small",
            "actions": [
                {
                    "type": "Action.ToggleVisibility",
                    "title": _HIDE_TITLE,
                    "targetElements": [
                        {"elementId": _SHOW_ID, "isVisible": True},
                        {"elementId": _DETAIL_ID, "isVisible": False},
                        {"elementId": _HIDE_ID, "isVisible": False},
                    ],
                }
            ],
        },
    ]


def read_answer_action(value: dict[str, Any]) -> tuple[str, int] | None:
    """The card and the option a press names, or None if it is not ours.

    Read as strictly as it is written. Teams hands back whatever was put in the
    button, plus whatever the client chose to add, so neither half is trusted
    past its shape: the token is resolved against the stored card and the
    position against the form that card was posted with.
    """
    action = value.get("action")
    if not isinstance(action, dict) or action.get("verb") != ANSWER_VERB:
        return None
    data = action.get("data")
    carried = data.get(_ANSWER_DATA) if isinstance(data, dict) else None
    if not isinstance(carried, dict):
        return None
    token = carried.get("token")
    position = carried.get("position")
    if not isinstance(token, str) or not token:
        return None
    if isinstance(position, bool) or not isinstance(position, int) or position < 1:
        return None
    return token, position


def read_interrupt_action(value: dict[str, Any]) -> str | None:
    """The turn a stop press names, or None if the press is not one.

    Read as strictly as the answer beside it, and what comes back is a claim
    rather than a fact: the session a press stops is the one behind the card
    the press arrived on, and this says only which of that session's turns the
    button was drawn against.
    """
    action = value.get("action")
    if not isinstance(action, dict) or action.get("verb") != INTERRUPT_VERB:
        return None
    data = action.get("data")
    carried = data.get(_INTERRUPT_DATA) if isinstance(data, dict) else None
    if not isinstance(carried, dict):
        return None
    turn_id = carried.get("turn")
    if not isinstance(turn_id, str) or not turn_id:
        return None
    return turn_id


def _read_card_button(value: dict[str, Any]) -> tuple[str, str] | None:
    """The action id and value a card button press carries, or None if not one.

    Only shape is checked here: core matches both against the buttons the
    card on that message actually drew."""
    action = value.get("action")
    if not isinstance(action, dict) or action.get("verb") != CARD_BUTTON_VERB:
        return None
    data = action.get("data")
    carried = data.get(_CARD_BUTTON_DATA) if isinstance(data, dict) else None
    if not isinstance(carried, dict):
        return None
    action_id = carried.get("action")
    pressed = carried.get("value")
    if not isinstance(action_id, str) or not action_id.startswith(UI_ACTION_PREFIX):
        return None
    if not isinstance(pressed, str) or not pressed:
        return None
    return action_id, pressed


def _read_invite_button(value: dict[str, Any]) -> str | None:
    """The agent an Invite press names, or None if the press is not one.

    Only shape is checked here: core looks the agent up, and the presser is
    held to the rule `!invite-agent` is."""
    action = value.get("action")
    if not isinstance(action, dict) or action.get("verb") != INVITE_VERB:
        return None
    data = action.get("data")
    carried = data.get(_INVITE_DATA) if isinstance(data, dict) else None
    if not isinstance(carried, dict):
        return None
    agent_id = carried.get("agent")
    if not isinstance(agent_id, str) or not agent_id:
        return None
    return agent_id


def read_press(value: dict[str, Any]) -> tuple[str, str] | None:
    """The Switch action a press carries and what it names, or None if not ours.

    The kinds of button that arrive here name different things — an option's
    press names the card, a stop names the turn, an Invite names the agent —
    but they leave by the same door, because what happens next is the same for
    all of them: hand the press to the shared inbound path and answer the
    invoke with whatever came back.
    """
    turn_id = read_interrupt_action(value)
    if turn_id is not None:
        return INTERRUPT_ACTION, turn_id
    button = _read_card_button(value)
    if button is not None:
        return button
    agent_id = _read_invite_button(value)
    if agent_id is not None:
        return INVITE_ACTION, agent_id
    answer = read_answer_action(value)
    if answer is None:
        return None
    token, position = answer
    return position_action(position), token


def _schema_version(below: list[dict[str, Any]]) -> str:
    """The oldest schema that can draw this card.

    Worth working out rather than assuming, because a client too old for the
    version a card names drops the whole card and shows `fallbackText`.
    `Action.Execute` is the only thing built here that needs the newer schema,
    so a card that merely folds its log away asks for no more than a plain
    message does.
    """
    for element in below:
        if element.get("type") == "Table" or element.get("type", "").startswith(
            "Chart."
        ):
            return _ACTION_VERSION
        for action in element.get("actions", ()):
            if action.get("type") == "Action.Execute":
                return _ACTION_VERSION
    return _BASE_VERSION


def _avatar_column(agent: AgentRendering) -> list[dict[str, Any]]:
    if agent.icon_url is None:
        return []
    return [
        {
            "type": "Column",
            "width": "auto",
            "items": [
                {
                    "type": "Image",
                    "url": agent.icon_url,
                    "size": "Small",
                    "style": "Person",
                    "altText": agent.field_label,
                }
            ],
        }
    ]


def agent_message_card(
    agent: AgentRendering,
    body: str,
    mentions: list[dict[str, Any]],
    below: list[dict[str, Any]],
) -> dict[str, Any]:
    """An Adaptive Card that labels a message with the sending agent's identity.

    Teams has a single bot identity and no per-message username override (unlike
    Slack), so each Switch agent is presented as a card whose header carries the
    agent's avatar + name, with the message body beneath. ``body`` should already
    be run through ``translate_outbound`` (Adaptive Card TextBlocks render a
    markdown subset: bold, italic, links, lists).

    ``agent`` is resolved by the caller — one lookup gives the label, its escaped
    form and the icon — because resolving it is async and this builder is not.
    Which form goes where is the point of taking the whole rendering: the header
    is an ordinary TextBlock and so renders the markdown subset, while
    ``altText`` is read out verbatim by a screen reader.

    The body becomes one TextBlock per line rather than one for the whole of it
    — see ``body_blocks`` for why. ``fallbackText`` keeps the body as it came
    in, because nothing renders it as a card.

    ``mentions`` are Bot Framework mention entities matching ``<at>`` markup in
    ``body``. A card carries them under ``msteams`` rather than on the activity,
    and without them the markup renders as inert text and the person is never
    notified.

    ``below`` are card elements appended under the body — an open request
    card's option buttons, or an ended turn's folded-away log, and an empty list
    for everything else. They set the schema version between them, because what
    a card needs to be drawn is decided by what is in it."""
    return agent_card(agent, body, mentions, [*body_blocks(body), *below])


def agent_card(
    agent: AgentRendering,
    body: str,
    mentions: list[dict[str, Any]],
    content: list[dict[str, Any]],
) -> dict[str, Any]:
    """The agent's header with `content` under it, and `body` as the text a
    surface that cannot draw the card shows instead."""
    card: dict[str, Any] = {
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "type": "AdaptiveCard",
        "version": _schema_version(content),
        # Plain-text representation for surfaces that can't render the card
        # inline (mobile, notification toasts, copy-link/search previews); its
        # absence is what makes Teams show the "cards.unsupported" placeholder.
        "fallbackText": f"{agent.body_label}: {body}",
        "body": [
            {
                "type": "ColumnSet",
                "columns": [
                    *_avatar_column(agent),
                    {
                        "type": "Column",
                        "width": "stretch",
                        "verticalContentAlignment": "Center",
                        "items": [
                            {
                                "type": "TextBlock",
                                "text": agent.body_label,
                                "weight": "Bolder",
                                "wrap": True,
                                "spacing": "None",
                            }
                        ],
                    },
                ],
            },
            *content,
        ],
    }
    if mentions:
        card["msteams"] = {"entities": mentions}
    return card


def card_attachment(card: dict[str, Any]) -> dict[str, Any]:
    """Wrap an Adaptive Card as a Bot Framework activity attachment."""
    return {"contentType": ADAPTIVE_CARD_CONTENT_TYPE, "content": card}


def _table(
    headers: list[str],
    rows: list[list[str]],
    align: Sequence[str] | None,
    text: Callable[[str], str],
) -> dict[str, Any]:
    return {
        "type": "Table",
        "columns": [{"width": 1} for _ in headers]
        if align is None
        else [{"width": 1, "horizontalCellContentAlignment": a.title()} for a in align],
        "rows": [
            {
                "type": "TableRow",
                "cells": [
                    {
                        "type": "TableCell",
                        "items": [{"type": "TextBlock", "text": text(c), "wrap": True}],
                    }
                    for c in row
                ],
            }
            for row in [headers, *rows]
        ],
    }


def _chart(props: ChartProps, text: Callable[[str], str]) -> dict[str, Any]:
    """A chart element, falling back to its data as a table on a client that
    draws no charts. Teams has no area chart, so an area is drawn as a line."""
    chart = props.chart
    if isinstance(chart, PieChart):
        return {
            "type": "Chart.Pie",
            "title": props.title,
            "data": [{"legend": s.label, "value": s.value} for s in chart.segments],
            "fallback": _table(
                ["", props.title],
                [[s.label, f"{s.value:g}"] for s in chart.segments],
                None,
                text,
            ),
        }
    element: dict[str, Any] = {
        "type": "Chart.VerticalBar.Grouped" if chart.type == "bar" else "Chart.Line",
        "title": props.title,
        "data": [
            {
                "legend": s.name,
                "values": [
                    {"x": c, "y": v}
                    for c, v in zip(chart.categories, s.values, strict=True)
                ],
            }
            for s in chart.series
        ],
        "fallback": _table(
            [chart.xLabel or "", *(s.name for s in chart.series)],
            [
                [c, *(f"{s.values[i]:g}" for s in chart.series)]
                for i, c in enumerate(chart.categories)
            ],
            None,
            text,
        ),
    }
    if chart.xLabel:
        element["xAxisTitle"] = chart.xLabel
    if chart.yLabel:
        element["yAxisTitle"] = chart.yLabel
    return element


def _card_action(props: ButtonProps | LinkButtonProps) -> dict[str, Any]:
    if isinstance(props, LinkButtonProps):
        return {"type": "Action.OpenUrl", "title": props.label, "url": props.url}
    action_id, value = button_action(props)
    action: dict[str, Any] = {
        "type": "Action.Execute",
        "title": props.label,
        "verb": CARD_BUTTON_VERB,
        "data": {_CARD_BUTTON_DATA: {"action": action_id, "value": value}},
        "fallback": "drop",
    }
    if props.style == "primary":
        action["style"] = "positive"
    elif props.style == "danger":
        action["style"] = "destructive"
    return action


def ui_spec_elements(spec: UISpec, text: Callable[[str], str]) -> list[dict[str, Any]]:
    """A card (`ui_spec`) as Adaptive Card elements, in one flat list so they
    sit under the agent's header like a message body does.

    `text` renders a string the card's author wrote for a TextBlock or a
    FactSet, which Teams reads as markdown; it is applied to every such string.
    Chart labels, image alt text and button titles are not markdown and go as
    written. A Divider draws as a separator above the element after it."""
    out: list[dict[str, Any]] = []
    separate = False

    def add(*elements: dict[str, Any]) -> None:
        nonlocal separate
        for element in elements:
            if separate:
                element["separator"] = True
                separate = False
            out.append(element)

    def walk(key: str) -> None:
        nonlocal separate
        element = spec.elements[key]
        p = element.props
        if isinstance(p, CardProps):
            if p.title:
                add(
                    {
                        "type": "TextBlock",
                        "text": text(p.title),
                        "size": "Large",
                        "weight": "Bolder",
                        "wrap": True,
                    }
                )
            if p.subtitle:
                add(
                    {
                        "type": "TextBlock",
                        "text": text(p.subtitle),
                        "isSubtle": True,
                        "wrap": True,
                        "spacing": "None",
                    }
                )
            if p.imageUrl:
                add({"type": "Image", "url": p.imageUrl, "altText": p.title or ""})
        elif isinstance(p, TextProps):
            style: dict[str, Any] = (
                {"isSubtle": True}
                if p.style == "muted"
                else {"weight": "Bolder"}
                if p.style == "bold"
                else {}
            )
            add(*({**b, **style} for b in body_blocks(text(p.content))))
            return
        elif isinstance(p, FieldsProps):
            add(
                {
                    "type": "FactSet",
                    "facts": [
                        {"title": text(f.label), "value": text(f.value)}
                        for c in element.children
                        if isinstance(f := spec.elements[c].props, FieldProps)
                    ],
                }
            )
            return
        elif isinstance(p, TableProps):
            add(_table(p.headers, p.rows, p.align, text))
            if p.caption:
                add(
                    {
                        "type": "TextBlock",
                        "text": text(p.caption),
                        "isSubtle": True,
                        "wrap": True,
                        "spacing": "Small",
                    }
                )
            return
        elif isinstance(p, ChartProps):
            add(_chart(p, text))
            return
        elif isinstance(p, DividerProps):
            separate = True
            return
        elif isinstance(p, ImageProps):
            add({"type": "Image", "url": p.url, "altText": p.alt})
            return
        elif isinstance(p, ActionsProps):
            add(
                {
                    "type": "ActionSet",
                    "actions": [
                        _card_action(b)
                        for c in element.children
                        if isinstance(
                            b := spec.elements[c].props, ButtonProps | LinkButtonProps
                        )
                    ],
                }
            )
            return
        for child in element.children:
            walk(child)

    walk(spec.root)
    return out


def settle_card(card: dict[str, Any], line: str) -> dict[str, Any]:
    """The card with every button that answers it taken off and `line` under
    it, so it cannot be answered twice. Link buttons stay."""
    body: list[dict[str, Any]] = []
    for element in card["body"]:
        if element.get("type") == "ActionSet":
            links = [
                a
                for a in element.get("actions") or []
                if a.get("type") == "Action.OpenUrl"
            ]
            if not links:
                continue
            element = {**element, "actions": links}
        body.append(element)
    body.append({"type": "TextBlock", "text": line, "wrap": True, "isSubtle": True})
    return {**card, "body": body}

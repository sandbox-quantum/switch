"""Every card the Teams bridge draws is valid against Microsoft's Adaptive
Cards 1.5 schema, so a structural mistake fails here rather than as a card
Teams refuses and the reader never sees.

`schemas/adaptive-cards/adaptive-card-1.5.json` is Microsoft's own schema,
vendored unchanged from
https://raw.githubusercontent.com/microsoft/AdaptiveCards/14ec47bea7210323245fff3308d1a83e83a59189/schemas/1.5.0/adaptive-card.json
(the file adaptivecards.io serves). It is MIT licensed, Copyright (c)
Microsoft; the license is beside it in `schemas/adaptive-cards/LICENSE`.

That schema does not know what only Teams draws: the `Chart.*` elements, the
`CodeBlock` element and the card's `msteams` property. `_TEAMS` adds those,
from Microsoft's documentation of each:

- Charts: https://learn.microsoft.com/en-us/microsoftteams/platform/task-modules-and-cards/cards/charts-in-adaptive-cards
  (the properties tables, and `legend`, which every example's data carries)
- CodeBlock: https://learn.microsoft.com/en-us/microsoftteams/platform/task-modules-and-cards/cards/cards-format#codeblock-in-adaptive-cards
- `msteams.entities` mentions and `msteams.width`: https://learn.microsoft.com/en-us/microsoftteams/platform/task-modules-and-cards/cards/cards-format#mention-support-within-adaptive-cards

The element properties every one of them takes (`spacing`, `separator`,
`fallback` and the rest) are the ones the charts page lists for each element.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from switch_core.bridges.agent.agent_change_requests import again_card, notice_card
from switch_core.bridges.collaboration.adapter import AgentRendering, TurnActivity
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.teams.cards import agent_message_card
from switch_core.ui_spec import UISpec, parse_ui_spec

from . import test_teams_card_fit as fit
from .session_fixtures import _item, _turn
from .test_teams_activity_fold import _ended
from .test_teams_sdk_only import AGENT, CHANNEL, ROOT, _activity, _card, _teams
from .test_teams_ui_cards import FULL, _el, _handled, _spec

_SCHEMA = (
    Path(__file__).parent / "schemas" / "adaptive-cards" / "adaptive-card-1.5.json"
)

_ELEMENT = {
    "fallback": {
        "anyOf": [
            {"$ref": "#/definitions/ImplementationsOf.Element"},
            {"$ref": "#/definitions/FallbackOption"},
        ]
    },
    "grid.area": {"type": "string"},
    "height": {"enum": ["auto", "stretch"]},
    "horizontalAlignment": {"$ref": "#/definitions/HorizontalAlignment"},
    "id": {"type": "string"},
    "isVisible": {"type": "boolean"},
    "lang": {"type": "string"},
    "requires": {"type": "object"},
    "separator": {"type": "boolean"},
    "spacing": {"$ref": "#/definitions/Spacing"},
    "targetWidth": {"type": "string"},
}


def _element(kind: str, required: list[str], **properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"type": {"enum": [kind]}, **properties, **_ELEMENT},
        "required": ["type", *required],
        "additionalProperties": False,
    }


def _series(x: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "legend": {"type": "string"},
                "color": {"type": "string"},
                "values": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"x": x, "y": {"type": "number"}},
                        "required": ["x", "y"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["values"],
            "additionalProperties": False,
        },
    }


_AXES = {"xAxisTitle": {"type": "string"}, "yAxisTitle": {"type": "string"}}
_COLOURS = {"color": {"type": "string"}, "colorSet": {"type": "string"}}

_TEAMS = {
    "Chart.Pie": _element(
        "Chart.Pie",
        ["data"],
        title={"type": "string"},
        colorSet={"type": "string"},
        data={
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "legend": {"type": "string"},
                    "value": {"type": "number"},
                    "color": {"type": "string"},
                },
                "required": ["value"],
                "additionalProperties": False,
            },
        },
    ),
    "Chart.VerticalBar.Grouped": _element(
        "Chart.VerticalBar.Grouped",
        ["data"],
        title={"type": "string"},
        data=_series({"type": "string"}),
        showBarValues={"type": "boolean"},
        stacked={"type": "boolean"},
        **_AXES,
        **_COLOURS,
    ),
    "Chart.Line": _element(
        "Chart.Line",
        ["data"],
        title={"type": "string"},
        data=_series({"type": ["string", "number"]}),
        **_AXES,
        **_COLOURS,
    ),
    "CodeBlock": _element(
        "CodeBlock",
        ["codeSnippet", "language"],
        codeSnippet={"type": "string"},
        language={
            "enum": [
                *(
                    "Bash C C++ C# CSS DOS Go GraphQL HTML Java JavaScript JSON "
                    "Perl PHP PowerShell Python SQL TypeScript"
                ).split(),
                "Visual Basic",
                "Verilog",
                "VHDL",
                "XML",
                "PlainText",
            ]
        },
        startLineNumber={"type": "number"},
    ),
}

_MSTEAMS = {
    "type": "object",
    "properties": {
        "entities": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {"enum": ["mention"]},
                    "text": {"type": "string", "pattern": "^<at>.+</at>$"},
                    "mentioned": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                        },
                        "required": ["id", "name"],
                        "additionalProperties": False,
                    },
                },
                "required": ["type", "text", "mentioned"],
                "additionalProperties": False,
            },
        },
        "width": {"enum": ["Full"]},
    },
    "additionalProperties": False,
}


def _validator() -> jsonschema.Draft6Validator:
    schema = json.loads(_SCHEMA.read_text())
    definitions = schema["definitions"]
    for kind, definition in _TEAMS.items():
        definitions[kind] = definition
        definitions["ImplementationsOf.Element"]["anyOf"].append(
            {"required": ["type"], "allOf": [{"$ref": f"#/definitions/{kind}"}]}
        )
    definitions["AdaptiveCard"]["properties"]["msteams"] = _MSTEAMS
    jsonschema.Draft6Validator.check_schema(schema)
    return jsonschema.Draft6Validator(schema)


VALIDATOR = _validator()


def _assert_valid(activity: dict[str, Any]) -> None:
    [attachment] = activity["attachments"]
    assert attachment["contentType"] == "application/vnd.microsoft.card.adaptive"
    card = attachment["content"]
    error = jsonschema.exceptions.best_match(VALIDATOR.iter_errors(card))
    assert error is None, f"{error.message} at {list(error.absolute_path)}"


def test_the_schema_catches_what_teams_would_refuse() -> None:
    """The check is only worth having if it fails a card Teams would not
    draw: an unknown element, a misspelt property, a bad enum value."""
    good = agent_message_card(
        AgentRendering(field_label="a", body_label="a", icon_url=None, is_agent=True),
        "```py\nx\n```",
        [],
        [],
    )
    for broken in (
        {"type": "Chart.Donut", "data": []},
        {"type": "TextBlock", "text": "x", "wrapp": True},
        {"type": "CodeBlock", "codeSnippet": "x", "language": "Rust"},
        {"type": "TextBlock", "text": "x", "spacing": "Huge"},
    ):
        card = copy.deepcopy(good)
        card["body"].append(broken)
        assert not VALIDATOR.is_valid(card), broken
    assert VALIDATOR.is_valid(good)


async def _posted(spec: UISpec) -> list[dict[str, Any]]:
    """The card as posted and as redrawn once answered, if it can be."""
    adapter, connector, _ = _handled()
    await adapter.send_ui_message(
        CHANNEL, AGENT, spec, "body", ROOT, room_wide_mention=False
    )
    buttons = [
        a
        for e in connector.sends[0]["activity"]["attachments"][0]["content"]["body"]
        if e["type"] == "ActionSet"
        for a in e["actions"]
        if a["type"] == "Action.Execute"
    ]
    if buttons:
        data = buttons[0]["data"]["switchCard"]
        await adapter.settle_card_press(
            InboundInteraction(
                channel_id=CHANNEL,
                sender_id="aad-kim",
                sender_name="kim",
                sender_display_name="Kim <b>",
                action_id=data["action"],
                value=data["value"],
                message_ref="MSG1",
            ),
            buttons[0]["title"],
            author=AGENT,
            spec=spec,
            body="body",
        )
    return [
        connector.sends[0]["activity"],
        *(update["activity"] for update in connector.updates),
    ]


def _chart(kind: str) -> dict[str, Any]:
    if kind == "pie":
        chart: dict[str, Any] = {
            "type": "pie",
            "segments": [{"label": "a", "value": 3}, {"label": "b", "value": 1}],
        }
    else:
        chart = {
            "type": kind,
            "categories": ["Mon", "Tue"],
            "series": [{"name": "req", "values": [1, 2.5]}],
            "xLabel": "Day",
            "yLabel": "Count",
        }
    return _el("Chart", title="Load", chart=chart)


COMPONENTS = {
    "card-header": _spec(
        {}, [], title="T", subtitle="sub", imageUrl="https://example.com/a.png"
    ),
    "text": _spec(
        {
            "a": _el("Text", content="**plain** <at>x</at>"),
            "b": _el("Text", content="muted", style="muted"),
            "c": _el("Text", content="bold", style="bold"),
        },
        ["a", "b", "c"],
    ),
    "text-with-code-and-table": _spec(
        {
            "t": _el(
                "Text", content="```sql\nselect 1\n```\n| a | b |\n|:-|-:|\n| 1 | 2 |"
            )
        },
        ["t"],
    ),
    "fields": _spec(
        {
            "f": _el("Fields", ["f1", "f2"]),
            "f1": _el("Field", label="Status", value="ok"),
            "f2": _el("Field", label="Took", value=3),
        },
        ["f"],
    ),
    "table": _spec(
        {
            "t": _el(
                "Table",
                headers=["a", "b"],
                rows=[["1", "2"]],
                align=["left", "center"],
                caption="c",
            )
        },
        ["t"],
    ),
    "table-unaligned": _spec(
        {"t": _el("Table", headers=["a"], rows=[["1"], [""]])}, ["t"]
    ),
    **{
        f"chart-{kind}": _spec({"c": _chart(kind)}, ["c"])
        for kind in ("pie", "bar", "line", "area")
    },
    "divider": _spec(
        {
            "a": _el("Text", content="one"),
            "d": _el("Divider"),
            "b": _el("Text", content="two"),
        },
        ["a", "d", "b"],
    ),
    "image": _spec(
        {"i": _el("Image", url="https://example.com/a.png", alt="x")}, ["i"]
    ),
    "buttons": _spec(
        {
            "a": _el("Actions", ["p", "d", "n", "l", "long"]),
            "p": _el("Button", id="p", label="Go", style="primary", value="g"),
            "d": _el("Button", id="d", label="Stop", style="danger"),
            "n": _el("Button", id="n", label="Maybe", style="default"),
            "l": _el("LinkButton", label="Docs", url="https://example.com/docs"),
            "long": _el("Button", id="long", label="Long", value="v" * 1500),
        },
        ["a"],
    ),
}


@pytest.mark.parametrize("spec", list(COMPONENTS.values()), ids=list(COMPONENTS))
async def test_each_component_draws_a_valid_card(spec: UISpec) -> None:
    for activity in await _posted(spec):
        _assert_valid(activity)


async def test_the_full_card_and_its_redraw_are_valid() -> None:
    posted, settled = await _posted(FULL)

    _assert_valid(posted)
    _assert_valid(settled)


@pytest.mark.parametrize(
    "build",
    [
        fit.max_table_and_charts,
        fit.max_texts_and_buttons,
        fit.max_fields,
        fit.max_images,
    ],
)
async def test_a_card_cut_down_to_fit_is_still_valid(build: Any) -> None:
    for activity in await _posted(build()):
        _assert_valid(activity)


async def test_approval_notices_are_valid_in_every_state() -> None:
    adapter, connector, _ = _handled()
    adapter.prime_mention_targets({"ada": "aad-ada"})
    ref = await adapter.admin_card(
        CHANNEL,
        "**helper** wants to change **builder**\n\n- name: `x`\n\nOnly @ada can approve",
        parse_ui_spec(notice_card("n-1")),
        ROOT,
        fallback="type `!agent-change builder confirm`",
        expires_at=datetime(2027, 1, 15, 8, 0, tzinfo=UTC),
    )
    assert ref is not None
    await adapter.update_admin_card(
        CHANNEL, ref, "Expired", parse_ui_spec(again_card("n-1")), None
    )
    await adapter.update_admin_card(CHANNEL, ref, "✅ Approved by ada", None, None)

    for activity in [
        connector.sends[0]["activity"],
        *(u["activity"] for u in connector.updates),
    ]:
        _assert_valid(activity)


async def test_a_message_with_code_tables_lists_and_mentions_is_valid() -> None:
    adapter, _ = _teams()
    adapter.prime_mention_targets({"ada": "aad-ada"})
    body = adapter.translate_outbound(
        "**Heading**\nhi @ada\n\n1. one\n2. two\n\n```python\nprint(1)\n```\n"
        "| a | b |\n|---|:-:|\n| @ada | 2 |\n\n~~~\nopen fence"
    )

    _assert_valid(await adapter._message_activity(AGENT, body, []))


async def test_code_and_tables_set_as_monospace_text_are_valid() -> None:
    adapter, _ = _teams()
    rows = "\n".join(f"| row {n} | {n} |" for n in range(300))
    code = "\n".join(f"x_{n} = {n}" for n in range(1500))
    body = f"| a | b |\n|---|---|\n{rows}\n\n```python\n{code}\n```"

    activity = await adapter._message_activity(AGENT, body, [])

    kinds = [e["type"] for e in activity["attachments"][0]["content"]["body"]]
    assert kinds.count("RichTextBlock") == 2
    _assert_valid(activity)


async def test_a_table_cut_across_messages_is_valid_in_every_part() -> None:
    adapter, connector = _teams()
    rows = "\n".join(f"| r{n} | {n} | :{n}: | x |" for n in range(400))
    body = f"| a | b | c | d |\n|:--|--:|:-:|---|\n{rows}"

    await adapter.send_message(CHANNEL, AGENT, body, ROOT)

    assert len(connector.sends) > 1
    for sent in connector.sends:
        _assert_valid(sent["activity"])


async def test_notices_drawn_as_cards_are_valid() -> None:
    adapter, connector = _teams()
    adapter.prime_mention_targets({"ada": "aad-ada"})

    await adapter.admin_message(
        CHANNEL,
        "@ada, the rooms (`ops` first):\n| room | agents |\n|---|--:|\n| ops | 3 |"
        "\n\n```bash\n!rooms\n```",
        ROOT,
    )

    [sent] = connector.sends
    _assert_valid(sent["activity"])


SessionCard = Callable[[], Awaitable[Any]]


async def _request() -> Any:
    return await _card()


async def _running_with_stop() -> Any:
    return TurnActivity(
        [_item(kind="assistant-message", title="", text="Looking now.")],
        _turn("running"),
        interrupt_turn_id="turn-1",
    )


async def _running() -> Any:
    return _activity()


async def _ended_with_its_log() -> Any:
    return _ended("Read a file", "Ran a test")


@pytest.mark.parametrize(
    "content",
    [_request, _running_with_stop, _running, _ended_with_its_log],
    ids=["request", "running-with-stop", "running", "ended-with-its-log"],
)
async def test_session_cards_are_valid(content: SessionCard) -> None:
    adapter, connector, _ = _handled()

    await adapter.post_rich(CHANNEL, AGENT, await content(), ROOT)

    [sent] = connector.sends
    _assert_valid(sent["activity"])
    if content is _ended_with_its_log:
        body = sent["activity"]["attachments"][0]["content"]["body"]
        assert "Container" in [e["type"] for e in body]

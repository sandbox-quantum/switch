"""Any card the validator accepts reaches Teams as a card: fitted under what
the Bot Connector accepts, its settled redraw included, with whatever was cut
shown to the reader rather than the whole card refused and posted as text.

Each spec here is built at the validator's own limits (`ui_spec`), and each is
sent with the longest body a message may have, which Teams carries beside the
card as its preview and its `fallbackText`."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.teams.adapter import TeamsAdapter
from switch_core.bridges.collaboration.teams.cards import read_press
from switch_core.bridges.collaboration.teams.connector import checked_payload
from switch_core.ui_spec import (
    ANSWERER_NAME_MAX,
    BUTTON_LABEL_MAX,
    BUTTON_VALUE_MAX,
    CHART_AXIS_LABEL_MAX,
    CHART_LABEL_MAX,
    CHART_POINTS_MAX,
    CHART_SERIES_MAX,
    CHART_TITLE_MAX,
    FIELD_TEXT_MAX,
    FIELDS_PER_SECTION,
    HEADER_TEXT_MAX,
    IMAGE_ALT_MAX,
    MAX_BLOCKS,
    TABLE_CHARS_MAX,
    TABLE_COLUMNS_MAX,
    TABLE_ROWS_MAX,
    TEXT_MAX,
    URL_MAX,
    UISpec,
    answerer_name,
    card_buttons,
    pressed_button,
)

from .test_teams_sdk_only import AGENT, CHANNEL, ROOT, _Connector, _teams
from .test_teams_ui_cards import _el, _spec

LONGEST_BODY = "b" * 65536


def _max_table() -> dict[str, Any]:
    columns = TABLE_COLUMNS_MAX
    rows = TABLE_ROWS_MAX - 1
    cell = TABLE_CHARS_MAX // (columns * (rows + 1))
    return _el(
        "Table",
        headers=[f"{n:0{cell}d}" for n in range(columns)],
        rows=[["c" * cell] * columns for _ in range(rows)],
        caption="t" * TEXT_MAX,
    )


def _max_chart(kind: str) -> dict[str, Any]:
    return _el(
        "Chart",
        title="T" * CHART_TITLE_MAX,
        chart={
            "type": kind,
            "categories": [f"{n:0{CHART_LABEL_MAX}d}" for n in range(CHART_POINTS_MAX)],
            "series": [
                {
                    "name": f"{n:0{CHART_LABEL_MAX}d}",
                    "values": [123456.789] * CHART_POINTS_MAX,
                }
                for n in range(CHART_SERIES_MAX)
            ],
            "xLabel": "x" * CHART_AXIS_LABEL_MAX,
            "yLabel": "y" * CHART_AXIS_LABEL_MAX,
        },
    )


def _go() -> dict[str, Any]:
    return _el(
        "Button", id="go", label="<" * BUTTON_LABEL_MAX, value="v" * BUTTON_VALUE_MAX
    )


def max_table() -> UISpec:
    return _spec(
        {"t": _max_table(), "a": _el("Actions", ["go"]), "go": _go()},
        ["t", "a"],
        title="H" * HEADER_TEXT_MAX,
    )


def max_table_and_charts() -> UISpec:
    return _spec(
        {
            "t": _max_table(),
            "bar": _max_chart("bar"),
            "line": _max_chart("line"),
            "a": _el("Actions", ["go"]),
            "go": _go(),
        },
        ["t", "bar", "line", "a"],
        title="H" * HEADER_TEXT_MAX,
    )


def max_texts_and_buttons() -> UISpec:
    """Every block the validator allows a card with buttons, less the one
    its buttons take, as text at its longest; and as many buttons as one
    block holds, each with the longest label and value."""
    buttons = {
        f"b{n}": _el(
            "Button",
            id=f"b{n}",
            label="<" * BUTTON_LABEL_MAX,
            value=f"{n:04d}" + "v" * (BUTTON_VALUE_MAX - 4),
        )
        for n in range(25)
    }
    texts = {
        f"t{n}": _el("Text", content="x" * TEXT_MAX) for n in range(MAX_BLOCKS - 2)
    }
    return _spec(
        {**texts, "a": _el("Actions", list(buttons)), **buttons},
        [*texts, "a"],
    )


def max_fields() -> UISpec:
    sections = {
        f"f{n}": _el("Fields", [f"f{n}.{m}" for m in range(FIELDS_PER_SECTION)])
        for n in range(MAX_BLOCKS - 2)
    }
    fields = {
        f"f{n}.{m}": _el(
            "Field", label="L" * 8, value="v" * (FIELD_TEXT_MAX - len("*LLLLLLLL*\n"))
        )
        for n in range(MAX_BLOCKS - 2)
        for m in range(FIELDS_PER_SECTION)
    }
    return _spec(
        {**sections, **fields, "a": _el("Actions", ["go"]), "go": _go()},
        [*sections, "a"],
    )


def max_images() -> UISpec:
    images = {
        f"i{n}": _el(
            "Image",
            url="https://example.com/" + "p" * (URL_MAX - len("https://example.com/")),
            alt="a" * IMAGE_ALT_MAX,
        )
        for n in range(MAX_BLOCKS)
    }
    return _spec(images, list(images))


WORST_CASES = [
    pytest.param(max_table, id="max-table"),
    pytest.param(max_table_and_charts, id="max-table-and-two-max-charts"),
    pytest.param(max_texts_and_buttons, id="max-texts-and-max-buttons"),
    pytest.param(max_fields, id="max-fields"),
    pytest.param(max_images, id="max-images"),
]


async def _sent(spec: UISpec) -> tuple[TeamsAdapter, _Connector, dict[str, Any]]:
    adapter, connector = _teams()
    ref = await adapter.send_ui_message(
        CHANNEL, AGENT, spec, LONGEST_BODY, ROOT, room_wide_mention=False
    )
    assert ref == "MSG1"
    [sent] = connector.sends
    return adapter, connector, sent["activity"]


async def _settled(adapter: TeamsAdapter, connector: _Connector, spec: UISpec) -> Any:
    """The redraw naming who answered, with the longest name and label."""
    first = card_buttons(spec)[0]
    await adapter.settle_card_press(
        InboundInteraction(
            channel_id=CHANNEL,
            sender_id="aad-kim",
            sender_name="kim",
            sender_display_name=answerer_name("@" * (ANSWERER_NAME_MAX + 10)),
            action_id=f"switch.ui:{first.id}",
            value=first.value or first.id,
            message_ref="MSG1",
        ),
        max((b.label for b in card_buttons(spec)), key=len),
        author=AGENT,
        spec=spec,
        body=LONGEST_BODY,
    )
    [update] = connector.updates
    return update["activity"]


def _body(activity: dict[str, Any]) -> list[dict[str, Any]]:
    return list(activity["attachments"][0]["content"]["body"])


def _texts(activity: dict[str, Any]) -> list[str]:
    return [e["text"] for e in _body(activity) if e["type"] == "TextBlock"]


@pytest.mark.parametrize("build", WORST_CASES)
async def test_a_card_at_the_validators_limits_fits_with_its_redraw(build: Any) -> None:
    spec = build()

    adapter, connector, activity = await _sent(spec)

    checked_payload("send", activity)
    assert len(activity["summary"]) <= 1100
    assert len(activity["attachments"][0]["content"]["fallbackText"]) <= 1100
    if card_buttons(spec):
        checked_payload("update", await _settled(adapter, connector, spec))


@pytest.mark.parametrize(
    ("build", "rows_kept"),
    [
        pytest.param(max_table, True, id="max-table"),
        # Two charts at their limits leave the table only its header.
        pytest.param(max_table_and_charts, False, id="max-table-and-two-max-charts"),
    ],
)
async def test_a_table_too_long_for_the_card_says_how_many_rows_are_left_out(
    build: Any, rows_kept: bool, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        _, _, activity = await _sent(build())

    [table] = [e for e in _body(activity) if e["type"] == "Table"]
    shown = len(table["rows"]) - 1
    assert shown < TABLE_ROWS_MAX - 1
    assert (shown > 0) is rows_kept
    assert f"… {TABLE_ROWS_MAX - 1 - shown} more rows in Switch" in _texts(activity)
    assert f"its table shows {shown} of {TABLE_ROWS_MAX - 1} rows" in caplog.text


async def test_charts_give_up_their_tables_before_the_table_gives_up_rows(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        _, _, activity = await _sent(max_table_and_charts())

    charts = [e for e in _body(activity) if e["type"].startswith("Chart.")]
    assert len(charts) == 2
    assert all(chart["fallback"]["type"] == "TextBlock" for chart in charts)
    assert "the table behind each chart" in caplog.text


async def test_text_too_long_for_the_card_is_cut_where_the_reader_sees_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        _, _, activity = await _sent(max_texts_and_buttons())

    texts = [t for t in _texts(activity) if t.startswith("x")]
    assert len(texts) == MAX_BLOCKS - 2
    assert all(t.endswith("…") and len(t) < TEXT_MAX for t in texts)
    assert "its text is cut to" in caplog.text
    [actions] = [e for e in _body(activity) if e["type"] == "ActionSet"]
    assert len(actions["actions"]) == 25


async def test_what_still_does_not_fit_is_left_off_and_said_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        _, _, activity = await _sent(max_images())

    images = [e for e in _body(activity) if e["type"] == "Image"]
    assert 0 < len(images) < MAX_BLOCKS
    assert (
        f"… {MAX_BLOCKS - len(images)} more parts of this card are in Switch"
        in _texts(activity)
    )
    assert "parts are left off" in caplog.text


async def test_buttons_are_the_last_part_of_a_card_left_off() -> None:
    _, _, activity = await _sent(max_fields())

    body = _body(activity)
    facts = [e for e in body if e["type"] == "FactSet"]
    assert 0 < len(facts) < MAX_BLOCKS - 2
    assert body[-1]["type"] == "ActionSet"
    assert (
        f"… {MAX_BLOCKS - 2 - len(facts)} more parts of this card are in Switch"
        in _texts(activity)
    )


async def test_a_card_that_fits_is_left_whole() -> None:
    spec = _spec({"t": _el("Text", content="hello")}, ["t"], title="Hi")

    _, _, activity = await _sent(spec)

    assert _texts(activity) == ["Hi", "hello"]


async def test_a_button_whose_value_is_too_long_to_carry_is_pressed_by_position() -> (
    None
):
    """The value stays in the room's copy of the card, which the press is
    resolved against, so the card does not pay for it."""
    spec = max_texts_and_buttons()

    _, _, activity = await _sent(spec)

    [actions] = [e for e in _body(activity) if e["type"] == "ActionSet"]
    third = actions["actions"][2]
    pressed = read_press({"action": third})
    assert pressed == ("switch.ui:#3", "3")
    assert pressed_button(spec, *pressed) == card_buttons(spec)[2]
    assert "v" * 100 not in str(third)

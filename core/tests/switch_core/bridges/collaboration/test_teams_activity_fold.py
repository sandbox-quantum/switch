"""A Teams turn's tool calls, folded away under the status that summarises them.

Teams is the platform with no private reply channel outside a universal action
and no message a bot can post that only one reader sees. So the log is not
fetched on demand the way Discord's is — it travels in the card, hidden, and
`Action.ToggleVisibility` unhides it in the reader's own client. Nothing about
that press reaches Switch, which is the point: one reader opening the log
changes nothing for anyone else reading the same message.

The two things that fall out of drawing it that way, and are tested here:

- the fold is offered on an *ended* turn only. A running turn's card is
  rewritten on every tool call, and a rewritten card arrives folded shut.
- the card asks for no newer schema than a plain message does, because hiding
  and showing elements is two releases older than the base version. A fold
  costs no client the card.
"""

from __future__ import annotations

from typing import Any

from switch_core.bridges.collaboration.adapter import TurnActivity

from .session_fixtures import _item, _turn
from .test_teams_adapter import _card_text, _run
from .test_teams_sdk_only import (
    AGENT,
    CHANNEL,
    ROOT,
    _activity,
    _Connector,
    _teams,
)

SHOW_ID = "switchActivityShow"
HIDE_ID = "switchActivityHide"
DETAIL_ID = "switchActivityDetail"


def _ended(*titles: str) -> TurnActivity:
    """A finished turn that made the named calls, in the order named."""
    items = [
        _item(itemId=f"item-{position}", title=title)
        for position, title in enumerate(titles, start=1)
    ]
    return TurnActivity(items, _turn("completed"))


def _posted(connector: _Connector) -> dict[str, Any]:
    return dict(connector.sends[0]["activity"]["attachments"][0]["content"])


def _elements(card: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The fold's three elements, by id, or as many of them as are there."""
    return {
        str(block["id"]): block for block in card["body"] if block.get("id") is not None
    }


def _log_lines(card: dict[str, Any]) -> list[str]:
    """What the hidden container shows once a reader opens it."""
    detail = _elements(card)[DETAIL_ID]
    return [
        line
        for block in detail["items"]
        for line in str(block["text"]).split("\n")
        if line
    ]


def _fold(connector: _Connector) -> dict[str, dict[str, Any]]:
    return _elements(_posted(connector))


# ── When the fold is offered ─────────────────────────────────────────────────


def test_a_running_turn_is_offered_no_fold_because_the_next_call_would_shut_it() -> (
    None
):
    """Every change rewrites the card and a rewritten card arrives collapsed. A
    fold that snapped shut under a reader mid-read would be worse than the
    status line they already have."""
    adapter, connector = _teams()

    _run(adapter.post_rich(CHANNEL, AGENT, _activity(), ROOT))

    assert _fold(connector) == {}


# ── What opening it does ─────────────────────────────────────────────────────


def test_the_log_starts_hidden_and_so_does_the_button_that_closes_it() -> None:
    adapter, connector = _teams()

    _run(adapter.post_rich(CHANNEL, AGENT, _ended("Ran a test"), ROOT))

    fold = _fold(connector)
    assert fold[DETAIL_ID]["isVisible"] is False
    assert fold[HIDE_ID]["isVisible"] is False
    assert "isVisible" not in fold[SHOW_ID]


def test_opening_and_closing_are_exact_opposites_of_each_other() -> None:
    """An Adaptive Card action's title is fixed, so "show" and "hide" have to
    be two buttons that swap places. A reader sees exactly one of them, and it
    says what pressing it will do."""
    adapter, connector = _teams()

    _run(adapter.post_rich(CHANNEL, AGENT, _ended("Ran a test"), ROOT))

    fold = _fold(connector)
    show = fold[SHOW_ID]["actions"][0]
    hide = fold[HIDE_ID]["actions"][0]
    assert show["title"] == "Show activity"
    assert hide["title"] == "Hide activity"
    assert show["targetElements"] == [
        {"elementId": SHOW_ID, "isVisible": False},
        {"elementId": DETAIL_ID, "isVisible": True},
        {"elementId": HIDE_ID, "isVisible": True},
    ]
    assert hide["targetElements"] == [
        {"elementId": SHOW_ID, "isVisible": True},
        {"elementId": DETAIL_ID, "isVisible": False},
        {"elementId": HIDE_ID, "isVisible": False},
    ]


def test_a_press_on_the_fold_reaches_switch_in_no_way_at_all() -> None:
    """`ToggleVisibility` is drawn by the client and carries no verb and no
    data. That is what makes opening the log local to one reader, and it is
    also why an adapter with no interaction handler can still offer it."""
    adapter, connector = _teams()
    assert adapter._on_interaction is None

    _run(adapter.post_rich(CHANNEL, AGENT, _ended("Ran a test"), ROOT))

    fold = _fold(connector)
    assert {SHOW_ID, HIDE_ID, DETAIL_ID} <= set(fold)
    assert fold[SHOW_ID]["actions"]
    assert fold[HIDE_ID]["actions"]
    for element in fold.values():
        for action in element.get("actions", []):
            assert action["type"] == "Action.ToggleVisibility"
            assert "verb" not in action
            assert "data" not in action


# ── What it costs the card ───────────────────────────────────────────────────


def test_a_folded_card_asks_for_no_newer_schema_than_a_plain_message() -> None:
    """A client too old for the version a card names drops the whole card and
    shows `fallbackText`. Hiding elements predates the base version, so the
    fold is free — unlike `Action.Execute`, which is not."""
    adapter, connector = _teams()

    _run(adapter.post_rich(CHANNEL, AGENT, _ended("Ran a test"), ROOT))

    assert _posted(connector)["version"] == "1.4"


def test_the_folded_log_stays_out_of_the_notification_and_the_fallback() -> None:
    """`summary` is the toast and `fallbackText` is what a client that cannot
    draw the card shows. Both are the status: a log a reader has not opened is
    not something to push at them, or to unfold on their behalf."""
    adapter, connector = _teams()

    _run(adapter.post_rich(CHANNEL, AGENT, _ended("Read a secret file"), ROOT))

    activity = connector.sends[0]["activity"]
    assert "Read a secret file" not in activity["summary"]
    assert "Read a secret file" not in _posted(connector)["fallbackText"]
    assert "Read a secret file" not in _card_text(activity)


def test_host_text_in_the_log_goes_through_the_platforms_own_escape() -> None:
    """Every title in there came from a host, and a TextBlock renders markdown
    — including a `<at>` tag that `_mention_entities` would then pair with a
    real person."""
    adapter, connector = _teams()

    _run(adapter.post_rich(CHANNEL, AGENT, _ended("<at>alice</at>"), ROOT))

    assert "<at>alice</at>" not in "\n".join(_log_lines(_posted(connector)))

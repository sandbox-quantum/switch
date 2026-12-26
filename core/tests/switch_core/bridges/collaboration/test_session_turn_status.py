"""The live status line every SDK-publishing platform edits in place.

`test_session_turn_summary.py` covers the other neutral rendering — the one a
platform shows once, after the fact. This is the one that is rewritten while
the turn runs, so what it has to get right is tense: it must never describe a
turn that has ended as though it were still going, and on a platform that does
not report tool activity it must not report it here by the side door.
"""

from __future__ import annotations

import html
from datetime import UTC, datetime

import pytest

from switch_core.bridges.collaboration.session.renderers import MARKDOWN, Markup
from switch_core.bridges.collaboration.session.renderers.neutral import (
    turn_line,
    turn_status,
)
from switch_core.bridges.collaboration.session.renderers.slack import render_activity
from switch_core.bridges.collaboration.teams.adapter import _TEAMS_MARKUP
from switch_core.bridges.collaboration.telegram.adapter import TELEGRAM_HTML
from switch_core.db.models import AgentSessionActivityItem
from switch_core.session_activity.bridge_turns import shown_turn_view
from switch_core.session_activity.visibility import platform_viewer
from switch_core.sessions.contract import Item

from .session_fixtures import _item, _turn


def _identity(text: str) -> str:
    return text


def _call(status: str, title: str = "Did a thing") -> Item:
    return _item(kind="tool-activity", status=status, title=title)


def _status(items: list[Item], turn_state: str, *, tool_detail: bool) -> list[str]:
    return turn_status(
        items,
        _turn(turn_state),
        escape=_identity,
        limit=10_000,
        markup=MARKDOWN,
        tool_detail=tool_detail,
    ).splitlines()


def test_status_identifies_each_steered_message() -> None:
    items = [
        _item(kind="user-message", delivery="steered", text="Use the other file"),
        _item(kind="user-message", delivery="steered", text="Stop and check"),
        _item(kind="user-message", title="", text="Original prompt"),
    ]
    text = "\n".join(_status(items, "running", tool_detail=False))
    assert "Steered into this turn: Use the other file" in text
    assert "Steered into this turn: Stop and check" in text
    assert "2 messages steered into this turn." in text
    assert "Original prompt" not in text


@pytest.mark.parametrize(
    ("markup", "escape"),
    [
        (MARKDOWN, _identity),  # Mattermost, Discord
        (_TEAMS_MARKUP, _identity),
        (TELEGRAM_HTML, html.escape),
    ],
    ids=["markdown", "teams", "telegram"],
)
def test_every_platform_says_a_message_was_steered(
    markup: Markup, escape: object
) -> None:
    items = [_item(kind="user-message", delivery="steered", text="Use the other file")]
    text = turn_status(
        items,
        _turn("running"),
        escape=escape,  # type: ignore[arg-type]
        limit=10_000,
        markup=markup,
        tool_detail=True,
    )
    assert "1 message steered into this turn." in text
    assert "Steered into this turn: Use the other file" in text


# ── A turn that has ended is not still running ────────────────────────────────


def test_a_call_the_host_never_closed_is_not_counted_as_running_after_the_end() -> None:
    """The item keeps the status the host gave it; the tally stops repeating it.

    "▸ 1 running" under a headline saying the turn is over describes a turn
    nobody has. What the turn left behind is the state line's to say, in the
    tense that belongs to it.
    """
    items = [_call("failed"), _call("in-progress")]

    lines = _status(items, "completed", tool_detail=True)

    assert lines == ["**Turn complete. 1 step left unfinished.**", "✗ 1 failed"]


def test_an_ended_turn_with_nothing_wrong_reports_no_tally_at_all() -> None:
    """The state line already gave the total, so a second count adds nothing."""
    items = [_call("completed"), _call("completed")]

    lines = _status(items, "completed", tool_detail=True)

    assert lines == ["**Turn complete.**"]


def test_a_running_turn_still_says_what_is_running() -> None:
    """The present tense is only wrong once the turn is over."""
    items = [_call("completed"), _call("in-progress", title="Reading a file")]

    lines = _status(items, "running", tool_detail=True)

    assert lines == ["**Working…**", "Now: Reading a file", "▸ 1 running · ✓ 1 done"]


# ── A platform that does not report tool activity ─────────────────────────────


def test_healthy_calls_are_not_reported_where_tool_activity_is_not() -> None:
    """No line of the moment, and no count of calls that went fine."""
    items = [_call("completed"), _call("in-progress", title="Reading a file")]

    lines = _status(items, "running", tool_detail=False)

    assert lines == ["**Working…**"]


def test_a_call_that_failed_is_reported_even_there() -> None:
    """An outcome somebody has to act on is not progress chatter."""
    items = [_call("completed"), _call("failed"), _call("declined")]

    lines = _status(items, "running", tool_detail=False)

    assert lines == ["**Working…**", "✗ 1 failed · ⊘ 1 declined"]


# ── The message a problem gets of its own ─────────────────────────────────────


def _attention(summary: str, *, limit: int) -> list[str]:
    return turn_status(
        [],
        _turn("error"),
        escape=_identity,
        limit=limit,
        markup=MARKDOWN,
        error_summary=summary,
        tool_detail=True,
    ).splitlines()


def test_the_warning_is_the_whole_message() -> None:
    lines = _attention("The host is offline.", limit=10_000)

    assert lines == ["⚠️ The host is offline."]


def test_a_warning_too_long_for_the_message_is_cut() -> None:
    lines = _attention("The host is offline.", limit=10)

    assert len(lines) == 1
    assert len(lines[0]) <= 10
    assert lines[0].startswith("⚠️")


# ── A room that shows only that its agents are working ───────────────────────


def _row(item_id: str, kind: str, title: str, **fields: object) -> object:
    at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    return AgentSessionActivityItem(
        tenant_id="t",
        agent_id="agent",
        session_id="s",
        turn_id="turn-1",
        item_id=item_id,
        kind=kind,
        subagent=bool(fields.pop("subagent", False)),
        revision=1,
        status=str(fields.pop("status", "in-progress")),
        title=title,
        text=str(fields.pop("text", "")),
        room_id="buyer-room",
        target_room_id=fields.pop("target_room_id", None),
        description=fields.pop("description", None),
        tool=fields.pop("tool", None),
        occurred_at=at,
        created_at=at,
        updated_at=at,
    )


def _buyer_turn() -> list[object]:
    return [
        _row("turn", "turn", "", status="running"),
        _row("crm", "tool-activity", "salesforce: sf", tool="mcp__sf__query"),
        _row("child", "tool-activity", "Research pricing", subagent=True),
        _row(
            "there",
            "tool-activity",
            "mcp__switch__post_message",
            text="Deal desk: discount approved",
            target_room_id="internal-room",
        ),
        _row(
            "said", "assistant-message", "", text="Checking the CRM", status="completed"
        ),
    ]


def test_a_channel_is_never_shown_a_post_in_another_room() -> None:
    view = shown_turn_view(_buyer_turn(), platform_viewer(None))  # type: ignore[arg-type]

    assert view is not None
    # The agent's text in that turn would say what it posted, and where.
    assert [item.item_id for item in view.items] == ["crm", "child"]
    assert view.items[0].title == "salesforce: sf"


def test_a_channel_sees_nothing_the_agent_read_in_another_room() -> None:
    rows = [
        _row("turn", "turn", "", status="running"),
        _row(
            "read",
            "tool-activity",
            "mcp__switch__read_context",
            description="Check the deal desk's notes",
            text="Security review lands in Q3",
            target_room_id="internal-room",
        ),
        _row(
            "here",
            "tool-activity",
            "mcp__switch__read_context",
            description="Read the buyer's question",
            target_room_id="buyer-room",
        ),
        _row("rooms", "tool-activity", "mcp__switch__list_rooms"),
        # From a host that predates recording the room: read as in-room.
        _row(
            "old",
            "tool-activity",
            "mcp__switch__read_context",
            description="Catch up on the thread",
        ),
    ]
    view = shown_turn_view(rows, platform_viewer(None))  # type: ignore[arg-type]

    assert view is not None
    assert [(i.item_id, i.title, i.text, i.description) for i in view.items] == [
        ("read", "", "", None),
        ("here", "mcp__switch__read_context", "", "Read the buyer's question"),
        ("rooms", "", "", None),
        ("old", "mcp__switch__read_context", "", "Catch up on the thread"),
    ]


def test_a_status_room_names_no_tool_on_any_platform() -> None:
    view = shown_turn_view(
        _buyer_turn(),  # type: ignore[arg-type]
        platform_viewer({"agent_activity": "status"}),
    )

    assert view is not None
    assert [(i.item_id, i.title, i.text, i.tool, i.subagent) for i in view.items] == [
        ("crm", "", "", None, False),
        ("child", "", "", None, False),
    ]
    neutral = turn_status(
        view.items,
        view.turn,
        escape=_identity,
        limit=10_000,
        markup=MARKDOWN,
        tool_detail=False,
    )
    line = turn_line(
        view.items,
        view.turn,
        markup=MARKDOWN,
        escape=_identity,
        limit=10_000,
        clock=None,
        awaiting=None,
    )
    slack = render_activity(view.items, view.turn, status_only=True)
    for drawn in (neutral, line, slack.text, str(slack.blocks)):
        for leaked in ("salesforce", "sf", "Research", "post_message", "Deal desk"):
            assert leaked not in drawn, (leaked, drawn)
    assert neutral.startswith("**Working…")


def test_a_finished_status_turn_does_not_count_its_calls_on_slack() -> None:
    items = [_call("completed", ""), _call("completed", "")]
    slack = render_activity(
        items, _turn("completed"), elapsed_seconds=65, status_only=True
    )
    assert "tool call" not in slack.text
    assert "Worked for 1m 5s." in slack.text

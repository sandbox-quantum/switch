"""The line a Slack reader watches while an agent works, the clock in it, and
the counts on the first card behind it."""

from __future__ import annotations

import math

import pytest

from switch_core.bridges.collaboration.session.renderers import (
    WATCHED_CLOCK,
    clock_reading,
    every,
    format_clock,
    until_the_clock_moves,
)
from switch_core.bridges.collaboration.session.renderers.slack import (
    render_activity_plan,
    status_details,
    status_line,
)
from switch_core.session_activity.bridge_turns import TurnView, status_state
from switch_core.sessions.contract import Item, TurnUpsert

from .session_fixtures import _item, _turn


def _call(item_id: str, **fields: object) -> Item:
    return _item(itemId=item_id, **fields)


def _subagent(
    item_id: str, title: str, status: str = "in-progress", **fields: object
) -> Item:
    return _item(itemId=item_id, subagent=True, status=status, title=title, **fields)


def _steered(item_id: str) -> Item:
    return _item(
        itemId=item_id,
        kind="user-message",
        title="",
        text="also this",
        delivery="steered",
    )


def _with_tokens(count: int | None) -> TurnUpsert:
    return _turn().model_copy(update={"output_tokens": count})


# ── The clock ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("elapsed", "reading", "until_next"),
    [
        (0, 0, 5),
        (4, 0, 1),
        (29, 25, 1),
        (31, 30, 14),
        (299, 285, 1),
        (301, 300, 59),
        (3599, 3540, 1),
        (3601, 3600, 299),
        (4000, 3900, 200),
    ],
)
def test_the_watched_clock_moves_finely_at_first_and_coarser_later(
    elapsed: float, reading: float, until_next: float
) -> None:
    assert clock_reading(elapsed, WATCHED_CLOCK) == reading
    assert until_the_clock_moves(elapsed, WATCHED_CLOCK) == until_next


def test_a_reading_never_runs_backwards_where_the_step_changes() -> None:
    readings = [clock_reading(second, WATCHED_CLOCK) for second in range(0, 4000)]

    assert readings == sorted(readings)


def test_a_clock_measured_before_the_turn_started_reads_zero() -> None:
    assert clock_reading(-3, WATCHED_CLOCK) == 0
    assert until_the_clock_moves(-3, WATCHED_CLOCK) == 5


def test_a_steady_clock_moves_every_step_for_as_long_as_the_turn_runs() -> None:
    assert every(3.0) == ((math.inf, 3.0),)
    assert clock_reading(7, every(3.0)) == 6
    assert until_the_clock_moves(7, every(3.0)) == 2


@pytest.mark.parametrize(
    ("seconds", "said"),
    [
        (0, "0s"),
        (45, "45s"),
        (60, "1m"),
        (135, "2m 15s"),
        (720, "12m"),
        (3600, "1h"),
        (3900, "1h 5m"),
        (-1, "0s"),
    ],
)
def test_a_clock_reading_is_said_the_way_a_reader_says_it(
    seconds: float, said: str
) -> None:
    assert format_clock(seconds) == said


# ── The status line of a running turn ────────────────────────────────────────


def test_a_turn_that_has_done_nothing_yet_says_it_is_working_from_zero() -> None:
    assert status_line([], _turn(), elapsed_seconds=0) == "Working… · 0s"


def test_a_turn_with_nothing_measuring_it_leaves_the_clock_out() -> None:
    assert status_line([], _turn(), elapsed_seconds=None) == "Working…"


def test_the_newest_open_call_the_agent_described_says_what_it_is_doing() -> None:
    items = [
        _call("older", status="in-progress", description="Read the config"),
        _call("newer", status="in-progress", description="Run   the\nunit tests"),
        _call("undescribed", status="in-progress"),
    ]

    assert status_line(items, _turn(), elapsed_seconds=75) == (
        "Run the unit tests · 1m 15s"
    )


def test_between_steps_the_line_holds_the_last_step_the_agent_described() -> None:
    items = [
        _call("first", status="completed", description="Read the config"),
        _call("second", status="completed", description="Check the fixtures"),
        _call("quiet", status="completed"),
    ]

    assert status_line(items, _turn(), elapsed_seconds=5) == "Check the fixtures · 5s"


def test_an_open_described_step_wins_over_a_finished_one() -> None:
    items = [
        _call("open", status="in-progress", description="Run the tests"),
        _call("done", status="completed", description="Read the config"),
    ]

    assert status_line(items, _turn(), elapsed_seconds=5) == "Run the tests · 5s"


def test_with_nothing_described_yet_the_agent_is_working() -> None:
    assert status_line([_call("quiet")], _turn(), elapsed_seconds=5) == "Working… · 5s"


def test_the_status_line_never_names_a_tool_or_counts_anything() -> None:
    items = [
        _steered("m1"),
        _call("c1"),
        _call("live", status="in-progress", title="Bash rm -rf build"),
    ]

    line = status_line(items, _with_tokens(12_345), elapsed_seconds=5)

    assert line == "Working… · 5s"


# ── The counts on the first card ─────────────────────────────────────────────


def test_a_turn_with_nothing_to_count_has_no_details() -> None:
    assert status_details([], _turn()) is None


@pytest.mark.parametrize(
    ("tokens", "said"),
    [
        (356, "356 tokens"),
        (1000, "1k tokens"),
        (12_345, "12.3k tokens"),
        (999_960, "1M tokens"),
        (2_000_000, "2M tokens"),
    ],
)
def test_the_tokens_written_are_counted_the_way_claude_code_counts_them(
    tokens: int, said: str
) -> None:
    assert status_details([], _with_tokens(tokens)) == said


@pytest.mark.parametrize("tokens", [None, 0])
def test_a_turn_with_no_tokens_counted_does_not_mention_them(
    tokens: int | None,
) -> None:
    assert status_details([_call("c1")], _with_tokens(tokens)) == "1 tool call"


def test_one_tool_call_is_singular_and_more_are_plural() -> None:
    assert status_details([_call("c1")], _turn()) == "1 tool call"
    assert status_details([_call("c1"), _call("c2")], _turn()) == "2 tool calls"


def test_subagents_are_not_counted_as_tool_calls() -> None:
    items = [_call("c1"), _subagent("a1", "Explore the repo")]

    assert status_details(items, _turn()) == "1 tool call"


def test_the_messages_a_turn_answers_are_counted_once_there_is_more_than_one() -> None:
    plain = [_item(itemId="m0", kind="user-message", title="", text="do it")]
    steered = [*plain, _steered("m1"), _steered("m2")]

    assert status_details(plain, _turn()) is None
    assert status_details(steered, _turn()) == "Got 3 messages"


def test_the_details_read_messages_then_tokens_then_calls() -> None:
    items = [_steered("m1"), _steered("m2"), *[_call(f"c{n}") for n in range(4)]]

    assert status_details(items, _with_tokens(12_345)) == (
        "Got 3 messages · 12.3k tokens · 4 tool calls"
    )


def test_the_counts_are_the_first_cards_title_and_not_the_heading() -> None:
    items = [
        _call("c1"),
        _call("live", status="in-progress", description="Run the unit tests"),
    ]

    plan = render_activity_plan(items, _turn(), elapsed_seconds=40).blocks[0]

    assert plan["title"] == "Run the unit tests · 30s"
    assert plan["tasks"][0]["task_id"] == "switch-session"
    assert plan["tasks"][0]["title"] == "2 tool calls"
    assert plan["tasks"][0]["status"] == "in_progress"


# ── A turn still at work in the background ───────────────────────────────────


def test_one_background_subagent_is_named_by_its_title() -> None:
    items = [_call("c1"), _subagent("a1", "Review   the\ndiff")]

    assert status_line(items, _turn("completed"), elapsed_seconds=200) == (
        "Running in background · Review the diff · 3m 15s"
    )


def test_a_background_subagents_description_is_preferred_to_its_title() -> None:
    items = [_subagent("a1", "Reviewer", description="Check the error handling")]

    assert status_line(items, _turn("completed"), elapsed_seconds=10) == (
        "Running in background · Check the error handling · 10s"
    )


def test_one_untitled_background_subagent_is_a_background_task() -> None:
    items = [_subagent("a1", "")]

    assert status_line(items, _turn("completed"), elapsed_seconds=40) == (
        "Running background task… · 30s"
    )


def test_several_background_subagents_are_counted() -> None:
    items = [
        _subagent("a1", "Review the diff"),
        _subagent("a2", "Check the docs"),
        _subagent("a3", "Finished one", status="completed"),
    ]

    assert status_line(items, _turn("completed"), elapsed_seconds=10) == (
        "Running 2 background tasks… · 10s"
    )


def test_a_turn_in_the_background_keeps_its_counts_and_its_spinner() -> None:
    items = [_call("c1"), _subagent("a1", "Review the diff")]

    plan = render_activity_plan(items, _turn("completed"), elapsed_seconds=10)

    session = plan.blocks[0]["tasks"][0]
    assert status_details(items, _turn("completed")) == "1 tool call"
    assert session["title"] == "1 tool call"
    assert session["status"] == "in_progress"


# ── Where the turn's own state says more ─────────────────────────────────────


@pytest.mark.parametrize("status", ["queued", "interrupted", "error", "completed"])
def test_a_turn_that_is_not_working_has_no_status_line_or_details(
    status: str,
) -> None:
    items = [_call("c1"), _subagent("a1", "Review the diff", status="completed")]

    assert status_line(items, _turn(status), elapsed_seconds=10) is None
    assert status_details(items, _turn(status)) is None


@pytest.mark.parametrize("status", ["interrupted", "error"])
def test_a_stopped_or_failed_turn_is_not_running_in_the_background(
    status: str,
) -> None:
    items = [_subagent("a1", "Review the diff")]

    assert status_line(items, _turn(status), elapsed_seconds=10) is None
    assert status_details(items, _turn(status)) is None


# ── What the expanded status shows ───────────────────────────────────────────


def _reported(status: str = "running", **fields: object) -> TurnUpsert:
    return TurnUpsert.model_validate(
        {
            "type": "turn.upsert",
            "turnId": "turn",
            "status": status,
            "commandId": None,
            **fields,
        }
    )


_SHELL = [{"taskId": "b1", "description": "Watch the build", "kind": "shell"}]


def _tasks(items: list[Item], turn: TurnUpsert) -> list[dict[str, object]]:
    return render_activity_plan(items, turn, elapsed_seconds=10).blocks[0]["tasks"]


def _cards(items: list[Item], turn: TurnUpsert) -> list[tuple[str, str]]:
    return [(task["title"], task["status"]) for task in _tasks(items, turn)]


def _listed(task: dict[str, object]) -> list[str]:
    """A card's bulleted details, a line each."""
    lists = [
        element
        for element in task["details"]["elements"]  # type: ignore[index]
        if element["type"] == "rich_text_list"
    ]
    if not lists:
        return []
    [listing] = lists
    return [
        "".join(piece["text"] for piece in line["elements"])
        for line in listing["elements"]
    ]


def _remarks(task: dict[str, object]) -> list[str]:
    """The italic lines under a card's list, outside it."""
    remarks = []
    for element in task["details"]["elements"]:  # type: ignore[index]
        if element["type"] != "rich_text_section":
            continue
        [piece] = element["elements"]
        assert piece["style"] == {"italic": True}
        remarks.append(piece["text"])
    return remarks


def test_the_expanded_status_reads_counts_running_background_then_done() -> None:
    items = [
        _call("d1", title="git status", description="Check the tree"),
        _call("d2", title="ls -la"),
        _call(
            "c1",
            status="in-progress",
            title="npm test",
            description="Run the unit tests",
        ),
    ]
    turn = _reported(background=_SHELL, outputTokens=1200)

    assert _cards(items, turn) == [
        ("1.2k tokens · 3 tool calls", "in_progress"),
        ("Run the unit tests", "in_progress"),
        ("In background: Watch the build", "in_progress"),
        ("Done: 2 tool calls", "complete"),
    ]


def test_no_command_is_shown_for_a_running_call() -> None:
    items = [
        _call(
            "c1",
            status="in-progress",
            title="npm test",
            description="Run the unit tests",
        ),
        _call("c2", status="in-progress", title="ls -la"),
    ]

    cards = _tasks(items, _turn())[1:]

    assert [card["title"] for card in cards] == ["Run the unit tests", "Working…"]
    assert all("details" not in card for card in cards)


def test_the_done_card_counts_every_call_and_lists_only_the_described_ones() -> None:
    items = [
        _call("d1", title="git status", description="Check the tree"),
        _call("d2", title="ls -la"),
        _call("d3", title="rm x", status="failed", description="Remove the cache"),
    ]

    done = _tasks(items, _turn())[-1]

    assert done["title"] == "Done: 3 tool calls"
    assert _listed(done) == ["Check the tree", "✗ Remove the cache"]
    assert _remarks(done) == ["1 step was not described"]


def test_a_done_card_with_nothing_described_still_opens_to_say_so() -> None:
    done = _tasks([_call("d1", title="ls -la"), _call("d2", title="pwd")], _turn())[-1]

    assert done["title"] == "Done: 2 tool calls"
    assert _listed(done) == []
    assert _remarks(done) == ["2 steps were not described"]


def test_a_long_turn_lists_its_newest_finished_steps_and_says_how_many_are_left_out() -> (
    None
):
    items = [
        _call(f"d{n}", title=f"cmd {n}", description=f"Step {n}") for n in range(40)
    ]

    done = _tasks(items, _turn())[-1]

    assert _listed(done) == [f"Step {n}" for n in range(35, 40)]
    assert _remarks(done) == ["35 more not shown"]


def test_a_call_left_open_when_the_turn_stopped_is_listed_unfinished() -> None:
    items = [
        _call("c1", status="in-progress", title="npm test", description="Run the tests")
    ]

    cards = _tasks(items, _turn("interrupted"))

    assert [task["title"] for task in cards] == ["Switch session", "Done: 1 tool call"]
    assert _listed(cards[-1]) == ["Unfinished: Run the tests"]


def test_finished_subagents_are_counted_apart_on_the_done_card() -> None:
    items = [_call("d1", title="ls"), _subagent("a1", "Review", status="completed")]

    done = _tasks(items, _turn())[-1]

    assert done["title"] == "Done: 1 tool call · 1 subagent"
    assert _listed(done) == ["Subagent: Review — done"]
    assert _remarks(done) == ["1 step was not described"]


def test_several_background_jobs_are_listed_inside_one_card() -> None:
    turn = _reported(
        "completed",
        background=[
            *_SHELL,
            {"taskId": "t2", "description": "Review the diff", "kind": "subagent"},
        ],
    )

    card = _tasks([], turn)[1]

    assert card["title"] == "In background: 2 tasks"
    assert _listed(card) == ["Watch the build", "Subagent: Review the diff"]
    assert _remarks(card) == []


def test_a_long_background_list_shows_its_newest_five() -> None:
    turn = _reported(
        "completed",
        background=[
            {"taskId": f"t{n}", "description": f"Job {n}", "kind": "shell"}
            for n in range(8)
        ],
    )

    card = _tasks([], turn)[1]

    assert card["title"] == "In background: 8 tasks"
    assert _listed(card) == [f"Job {n}" for n in range(3, 8)]
    assert _remarks(card) == ["3 more not shown"]


def test_a_single_background_job_opens_to_its_kind() -> None:
    card = _tasks([], _reported("completed", background=_SHELL))[1]

    assert _listed(card) == ["Shell command"]


def test_the_counts_card_opens_to_every_figure() -> None:
    items = [
        _call("d1", title="ls"),
        _subagent("a1", "Review", status="completed"),
    ]
    card = _tasks(items, _reported(outputTokens=1200))[0]

    assert _listed(card) == [
        "Running for 10s",
        "Got 1 message",
        "Wrote 1.2k tokens",
        "1 tool call",
        "1 subagent",
    ]


def test_a_shell_left_in_the_background_keeps_the_status_up() -> None:
    turn = _reported("completed", background=_SHELL)

    assert status_line([], turn, elapsed_seconds=10) == (
        "Running in background · Watch the build · 10s"
    )
    assert _cards([], turn)[-1] == ("In background: Watch the build", "in_progress")


def test_the_hosts_empty_background_list_overrides_a_stale_subagent_row() -> None:
    turn = _reported("completed", background=[])

    assert (
        status_line([_subagent("a1", "Review the diff")], turn, elapsed_seconds=10)
        is None
    )


def test_a_background_subagent_is_not_shown_twice() -> None:
    items = [_subagent("a1", "Reviewer", description="Review the diff")]
    turn = _reported(
        background=[
            {"taskId": "t1", "description": "Review the diff", "kind": "subagent"}
        ]
    )

    assert _cards(items, turn)[1:] == [
        ("In background: Subagent: Review the diff", "in_progress")
    ]


def test_background_work_ending_redraws_the_status() -> None:
    def state(turn: TurnUpsert) -> str:
        return status_state(
            TurnView(
                turn=turn, items=[], row=None, started_at=None, steered_messages=[]
            ),  # type: ignore[arg-type]
            elapsed_seconds=None,
            interrupt_turn_id=None,
            clock_redraws=False,
            clock_schedule=WATCHED_CLOCK,
            clock_until=None,
            closed_by_platform=False,
            awaiting=None,
        )

    assert state(_reported("completed", background=_SHELL)) != state(
        _reported("completed", background=[])
    )


def test_a_turn_that_only_finished_subagents_counts_no_tool_calls() -> None:
    items = [_subagent("a1", "Review", status="completed")]

    assert _tasks(items, _turn())[-1]["title"] == "Done: 1 subagent"

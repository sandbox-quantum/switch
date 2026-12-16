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


def test_a_turn_that_has_done_nothing_yet_says_it_is_thinking_from_zero() -> None:
    assert status_line([], _turn(), elapsed_seconds=0, awaiting=None) == "Thinking · 0s"


def test_a_turn_with_nothing_measuring_it_leaves_the_clock_out() -> None:
    assert status_line([], _turn(), elapsed_seconds=None, awaiting=None) == "Thinking"


def test_the_newest_open_call_the_agent_described_says_what_it_is_doing() -> None:
    items = [
        _call("older", status="in-progress", description="Read the config"),
        _call("newer", status="in-progress", description="Run   the\nunit tests"),
        _call("undescribed", status="in-progress"),
    ]

    assert status_line(items, _turn(), elapsed_seconds=75, awaiting=None) == (
        "Run the unit tests · 1m 15s"
    )


def test_between_steps_the_line_says_the_agent_is_thinking() -> None:
    items = [
        _call("first", status="completed", description="Read the config"),
        _call("second", status="completed", description="Check the fixtures"),
        _call("quiet", status="completed"),
    ]

    assert (
        status_line(items, _turn(), elapsed_seconds=5, awaiting=None) == "Thinking · 5s"
    )


def test_an_open_described_step_wins_over_a_finished_one() -> None:
    items = [
        _call("open", status="in-progress", description="Run the tests"),
        _call("done", status="completed", description="Read the config"),
    ]

    assert (
        status_line(items, _turn(), elapsed_seconds=5, awaiting=None)
        == "Run the tests · 5s"
    )


def test_an_open_call_the_agent_did_not_describe_is_named_by_its_kind() -> None:
    items = [_call("quiet", status="in-progress", tool="Bash", title="Bash ls")]

    assert status_line(items, _turn(), elapsed_seconds=5, awaiting=None) == (
        "Running a command · 5s"
    )


def test_a_turn_waiting_on_a_person_says_so_in_place_of_its_step() -> None:
    items = [_call("open", status="in-progress", tool="Bash", title="Bash rm x")]

    assert status_line(items, _turn(), elapsed_seconds=5, awaiting="approval") == (
        "Waiting for approval · 5s"
    )
    assert status_line([], _turn(), elapsed_seconds=5, awaiting="answer") == (
        "Waiting for an answer · 5s"
    )


def test_the_status_line_never_names_a_tool_or_counts_anything() -> None:
    items = [
        _steered("m1"),
        _call("c1"),
        _call("live", status="in-progress", title="Bash rm -rf build"),
    ]

    line = status_line(items, _with_tokens(12_345), elapsed_seconds=5, awaiting=None)

    assert line == "Running a tool call · 5s"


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


def test_the_counts_are_the_last_cards_title_and_not_the_heading() -> None:
    items = [
        _call("c1"),
        _call("live", status="in-progress", description="Run the unit tests"),
    ]

    plan = render_activity_plan(items, _turn(), elapsed_seconds=40).blocks[0]

    assert plan["title"] == "Run the unit tests · 30s"
    assert plan["tasks"][-1]["task_id"] == "switch-session"
    assert plan["tasks"][-1]["title"] == "2 tool calls"
    assert plan["tasks"][-1]["status"] == "in_progress"


# ── A turn still at work in the background ───────────────────────────────────


def test_one_background_subagent_is_named_by_its_title() -> None:
    items = [_call("c1"), _subagent("a1", "Review   the\ndiff")]

    assert status_line(
        items, _turn("completed"), elapsed_seconds=200, awaiting=None
    ) == ("Review the diff · 3m 15s")


def test_a_background_subagents_description_is_preferred_to_its_title() -> None:
    items = [_subagent("a1", "Reviewer", description="Check the error handling")]

    assert status_line(
        items, _turn("completed"), elapsed_seconds=10, awaiting=None
    ) == ("Check the error handling · 10s")


def test_one_untitled_background_subagent_is_a_background_task() -> None:
    items = [_subagent("a1", "")]

    assert status_line(
        items, _turn("completed"), elapsed_seconds=40, awaiting=None
    ) == ("Background task · 30s")


def test_several_background_subagents_name_the_newest_and_count_the_rest() -> None:
    items = [
        _subagent("a1", "Review the diff"),
        _subagent("a2", "Check the docs"),
        _subagent("a3", "Finished one", status="completed"),
    ]

    assert status_line(
        items, _turn("completed"), elapsed_seconds=10, awaiting=None
    ) == ("Check the docs and 1 more · 10s")


def test_a_turn_in_the_background_keeps_its_counts_and_its_spinner() -> None:
    items = [_call("c1"), _subagent("a1", "Review the diff")]

    plan = render_activity_plan(items, _turn("completed"), elapsed_seconds=10)

    session = plan.blocks[0]["tasks"][-1]
    assert status_details(items, _turn("completed")) == "1 tool call"
    assert session["title"] == "1 tool call"
    assert session["status"] == "in_progress"


# ── Where the turn's own state says more ─────────────────────────────────────


@pytest.mark.parametrize("status", ["queued", "interrupted", "error", "completed"])
def test_a_turn_that_is_not_working_has_no_status_line_or_details(
    status: str,
) -> None:
    items = [_call("c1"), _subagent("a1", "Review the diff", status="completed")]

    assert status_line(items, _turn(status), elapsed_seconds=10, awaiting=None) is None
    assert status_details(items, _turn(status)) is None


@pytest.mark.parametrize("status", ["interrupted", "error"])
def test_a_stopped_or_failed_turn_is_not_running_in_the_background(
    status: str,
) -> None:
    items = [_subagent("a1", "Review the diff")]

    assert status_line(items, _turn(status), elapsed_seconds=10, awaiting=None) is None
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


def _card(items: list[Item], turn: TurnUpsert, task_id: str) -> dict[str, object]:
    [card] = [task for task in _tasks(items, turn) if task["task_id"] == task_id]
    return card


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


def test_the_expanded_status_reads_now_background_done_then_totals() -> None:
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
        ("Running a tool call", "in_progress"),
        ("In background: Watch the build", "in_progress"),
        ("Done: 2 tool calls", "complete"),
        ("1.2k tokens · 3 tool calls", "in_progress"),
    ]


def test_one_open_call_is_the_now_cards_title_and_several_are_listed() -> None:
    one = [
        _call(
            "c1",
            status="in-progress",
            tool="Bash",
            title="npm test",
            description="Run the tests",
        )
    ]
    three = [
        *one,
        _call("c2", status="in-progress", title="ls -la"),
        _call("c3", status="in-progress", title="make", description="Build the app"),
    ]

    assert _tasks(one, _turn())[0] == {
        "task_id": "switch-now",
        "title": "Running a command",
        "status": "in_progress",
    }
    now = _card(three, _turn(), "switch-now")
    assert now["title"] == "Running 3 tool calls"
    assert _listed(now) == ["Build the app", "Running a tool call", "Run the tests"]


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

    items.append(
        _call("c3", status="in-progress", title="make", description="Build the app")
    )

    now = _card(items, _turn(), "switch-now")

    assert _listed(now) == [
        "Build the app",
        "Running a tool call",
        "Run the unit tests",
    ]
    assert _remarks(now) == []
    assert not {"npm", "ls -la", "make"} & set(str(now).split())


def test_the_done_card_lists_every_call_by_its_description_or_its_kind() -> None:
    items = [
        _call("d1", title="git status", description="Check the tree"),
        _call("d2", title="ls -la"),
        _call("d3", title="rm x", status="failed", description="Remove the cache"),
    ]

    done = _card(items, _turn(), "switch-done")

    assert done["title"] == "Done: 3 tool calls"
    assert _listed(done) == [
        "Remove the cache · failed",
        "Ran a tool call",
        "Check the tree",
    ]
    assert _remarks(done) == []


@pytest.mark.parametrize(
    ("tool", "running", "ran"),
    [
        ("Bash", "Running a command", "Ran a command"),
        ("Read", "Reading a file", "Read a file"),
        ("mcp__switch__post_message", "Posting to the room", "Posted to the room"),
        (
            "mcp__atlassian__getJiraIssue",
            "Atlassian: get jira issue",
            "Atlassian: get jira issue",
        ),
        ("frobnicateWidgets", "Frobnicate widgets", "Frobnicate widgets"),
        (None, "Running a tool call", "Ran a tool call"),
    ],
)
def test_a_call_the_agent_did_not_describe_is_named_by_its_tool(
    tool: str | None, running: str, ran: str
) -> None:
    open_call = _call("c1", status="in-progress", tool=tool, title="cmd --flag")
    done_call = _call("d1", tool=tool, title="cmd --flag")

    assert _card([open_call], _turn(), "switch-now")["title"] == running
    assert _listed(_card([done_call], _turn(), "switch-done")) == [ran]


def test_a_done_card_with_nothing_described_lists_each_call_by_its_kind() -> None:
    done = _card(
        [_call("d1", title="ls -la", tool="Bash"), _call("d2", title="pwd")],
        _turn(),
        "switch-done",
    )

    assert done["title"] == "Done: 2 tool calls"
    assert _listed(done) == ["Ran a tool call", "Ran a command"]
    assert _remarks(done) == []


def test_a_step_says_how_long_it_ran_and_how_it_ended() -> None:
    items = [
        _call("d1", tool="Bash", title="ruff", description="Lint", status="failed"),
        _call("d2", tool="Read", title="Read x"),
        _call("c1", status="in-progress", description="Run the tests"),
        _call("c2", status="in-progress", tool="Grep", title="Grep x"),
    ]

    tasks = render_activity_plan(
        items,
        _turn(),
        elapsed_seconds=90,
        step_seconds={"d1": 3, "d2": 0.4, "c1": 77, "c2": 12},
    ).blocks[0]["tasks"]
    now, done = tasks[0], tasks[1]

    assert now["title"] == "Running 2 tool calls"
    assert _listed(now) == ["Searching files · 10s", "Run the tests · 1m 15s"]
    assert _listed(done) == ["Read a file · 0s", "Lint · 3s · failed"]


def test_one_open_call_carries_its_time_on_the_now_card() -> None:
    items = [_call("c1", status="in-progress", tool="Bash", title="sleep 80")]

    [now, _] = render_activity_plan(
        items, _turn(), elapsed_seconds=90, step_seconds={"c1": 80}
    ).blocks[0]["tasks"]

    assert now["title"] == "Running a command · 1m 15s"
    assert "details" not in now


def test_a_long_turn_lists_its_newest_finished_steps_and_says_how_many_are_left_out() -> (
    None
):
    items = [
        _call(f"d{n}", title=f"cmd {n}", description=f"Step {n}") for n in range(40)
    ]

    done = _card(items, _turn(), "switch-done")

    assert _listed(done) == [f"Step {n}" for n in range(39, 9, -1)]
    assert _remarks(done) == ["10 more not shown"]


def test_a_call_left_open_when_the_turn_stopped_is_listed_unfinished() -> None:
    items = [
        _call("c1", status="in-progress", title="npm test", description="Run the tests")
    ]

    cards = _tasks(items, _turn("interrupted"))

    assert [task["title"] for task in cards] == ["Done: 1 tool call", "Switch session"]
    assert _listed(cards[0]) == ["Run the tests · unfinished"]


def test_finished_subagents_are_counted_apart_on_the_done_card() -> None:
    items = [_call("d1", title="ls"), _subagent("a1", "Review", status="completed")]

    done = _card(items, _turn(), "switch-done")

    assert done["title"] == "Done: 1 tool call · 1 sub-agent"
    assert _listed(done) == ["Ran a sub-agent: Review", "Ran a tool call"]
    assert _remarks(done) == []


def test_several_background_jobs_are_listed_inside_one_card() -> None:
    turn = _reported(
        "completed",
        background=[
            *_SHELL,
            {"taskId": "t2", "description": "Review the diff", "kind": "subagent"},
        ],
    )

    card = _card([], turn, "switch-background")

    assert card["title"] == "In background: 2 tasks"
    assert _listed(card) == ["Sub-agent: Review the diff", "Watch the build"]
    assert _remarks(card) == []


def test_a_background_list_shows_its_newest_job_first() -> None:
    turn = _reported(
        "completed",
        background=[
            {"taskId": f"t{n}", "description": f"Job {n}", "kind": "shell"}
            for n in range(8)
        ],
    )

    card = _card([], turn, "switch-background")

    assert card["title"] == "In background: 8 tasks"
    assert _listed(card) == [f"Job {n}" for n in range(7, -1, -1)]
    assert _remarks(card) == []


def test_a_single_background_job_opens_to_its_kind() -> None:
    card = _card([], _reported("completed", background=_SHELL), "switch-background")

    assert _listed(card) == ["Running a command"]


def test_background_work_says_how_long_it_has_run() -> None:
    items = [
        _call("d1", title="sleep 100", description="Watch the build"),
        _subagent("a1", "Reviewer", description="Review the diff"),
    ]
    one = _reported("completed", background=_SHELL)
    two = _reported("completed", background=[*_SHELL, _REVIEWER])

    def background(turn: TurnUpsert) -> dict[str, object]:
        [card] = [
            task
            for task in render_activity_plan(
                items, turn, elapsed_seconds=90, step_seconds={"d1": 75, "a1": 20}
            ).blocks[0]["tasks"]
            if task["task_id"] == "switch-background"
        ]
        return card

    assert _listed(background(one)) == ["Running a command · 1m 15s"]
    assert _listed(background(two)) == [
        "Sub-agent: Review the diff · 20s",
        "Watch the build · 1m 15s",
    ]


def test_a_shell_left_in_the_background_keeps_the_status_up_without_a_clock() -> None:
    turn = _reported("completed", background=_SHELL)

    assert status_line([], turn, elapsed_seconds=10, awaiting=None) == "Watch the build"
    assert _cards([], turn)[0] == ("In background: Watch the build", "in_progress")


_REVIEWER = {"taskId": "t2", "description": "Review the diff", "kind": "subagent"}


def test_a_subagent_in_the_background_keeps_the_clock() -> None:
    alone = _reported("completed", background=[_REVIEWER])
    beside_a_shell = _reported("completed", background=[*_SHELL, _REVIEWER])

    assert (
        status_line([], alone, elapsed_seconds=10, awaiting=None)
        == "Review the diff · 10s"
    )
    assert status_line([], beside_a_shell, elapsed_seconds=10, awaiting=None) == (
        "Review the diff and 1 more · 10s"
    )


def test_unnamed_background_work_is_counted() -> None:
    one = _reported("completed", background=[{**_SHELL[0], "description": ""}])
    two = _reported(
        "completed",
        background=[
            {"taskId": f"t{n}", "description": "", "kind": "shell"} for n in range(2)
        ],
    )

    assert status_line([], one, elapsed_seconds=10, awaiting=None) == "Background task"
    assert (
        status_line([], two, elapsed_seconds=10, awaiting=None) == "2 background tasks"
    )


def test_the_hosts_empty_background_list_overrides_a_stale_subagent_row() -> None:
    turn = _reported("completed", background=[])

    assert (
        status_line(
            [_subagent("a1", "Review the diff")],
            turn,
            elapsed_seconds=10,
            awaiting=None,
        )
        is None
    )


def test_a_background_subagent_is_not_shown_twice() -> None:
    items = [_subagent("a1", "Reviewer", description="Review the diff")]
    turn = _reported(
        background=[
            {"taskId": "t1", "description": "Review the diff", "kind": "subagent"}
        ]
    )

    assert _cards(items, turn) == [
        ("Thinking", "in_progress"),
        ("In background: Sub-agent: Review the diff", "in_progress"),
        ("Switch session", "in_progress"),
    ]


def test_background_work_ending_redraws_the_status() -> None:
    def state(turn: TurnUpsert) -> str:
        return status_state(
            TurnView(
                turn=turn,
                items=[],
                row=None,
                started_at=None,
                steered_messages=[],
                finished_order=(),
                step_times={},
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


def test_the_clock_redraws_background_work_of_any_kind() -> None:
    def state(turn: TurnUpsert, elapsed: float) -> str:
        return status_state(
            TurnView(
                turn=turn,
                items=[],
                row=None,
                started_at=None,
                steered_messages=[],
                finished_order=(),
                step_times={},
            ),  # type: ignore[arg-type]
            elapsed_seconds=elapsed,
            interrupt_turn_id=None,
            clock_redraws=True,
            clock_schedule=WATCHED_CLOCK,
            clock_until=None,
            closed_by_platform=False,
            awaiting=None,
        )

    shell = _reported("completed", background=_SHELL)
    agent = _reported("completed", background=[_REVIEWER])

    assert state(shell, 10) != state(shell, 40)
    assert state(agent, 10) != state(agent, 40)


def test_a_turn_that_only_finished_subagents_counts_no_tool_calls() -> None:
    items = [_subagent("a1", "Review", status="completed")]

    assert _card(items, _turn(), "switch-done")["title"] == "Done: 1 sub-agent"


def test_a_background_job_moves_to_done_once_it_ends() -> None:
    items = [
        _call("d1", title="sleep 100", description="Watch the build"),
        _call("d2", title="git status", description="Check the tree"),
    ]

    running = _card(items, _reported("completed", background=_SHELL), "switch-done")
    ended = _card(items, _reported("completed", background=[]), "switch-done")

    assert running["title"] == "Done: 1 tool call"
    assert _listed(running) == ["Check the tree"]
    assert ended["title"] == "Done: 2 tool calls"
    assert _listed(ended) == ["Check the tree", "Watch the build"]


def test_a_failed_launch_stays_done_while_its_namesake_runs_in_background() -> None:
    items = [
        _call("d1", title="sleep 100", status="failed", description="Watch the build"),
        _call("d2", title="sleep 100", description="Watch the build"),
    ]

    done = _card(items, _reported("completed", background=_SHELL), "switch-done")

    assert done["title"] == "Done: 1 tool call"
    assert _listed(done) == ["Watch the build · failed"]


def test_the_done_card_lists_calls_in_the_order_they_finished() -> None:
    items = [
        _call("d1", title="make", description="Build the app"),
        _call("d2", title="npm test", description="Run the tests"),
        _call("d3", title="ls", description="List the files"),
        _call("d4", title="git status", description="Check the tree"),
    ]

    [done] = [
        task
        for task in render_activity_plan(
            items, _turn(), elapsed_seconds=10, finished_order=("d2", "d3", "d1")
        ).blocks[0]["tasks"]
        if task["task_id"] == "switch-done"
    ]

    assert _listed(done) == [
        "Check the tree",
        "Build the app",
        "List the files",
        "Run the tests",
    ]


def test_the_totals_card_never_opens_and_the_now_card_lists_the_running_steps() -> None:
    finished = [_call("d1", title="ls")]
    running = [
        *finished,
        _call("c1", status="in-progress", title="npm test", description="Run tests"),
        _call("c2", status="in-progress", title="make", description="Build the app"),
    ]

    idle = _card(finished, _reported(outputTokens=1200), "switch-session")
    busy = _card(running, _reported(outputTokens=1200), "switch-session")
    now = _card(running, _reported(outputTokens=1200), "switch-now")

    assert idle["title"] == "1.2k tokens · 1 tool call"
    assert "details" not in idle
    assert busy["title"] == "1.2k tokens · 3 tool calls"
    assert "details" not in busy
    assert _listed(now) == ["Build the app", "Run tests"]
    assert _remarks(now) == []


def test_the_now_card_says_what_the_turn_is_waiting_on() -> None:
    items = [
        _call("c1", status="in-progress", title="rm x", description="Clear the cache"),
        _call("c2", status="in-progress", title="ls", description="List the files"),
    ]

    def now(awaiting: str) -> dict[str, object]:
        tasks = render_activity_plan(
            items, _turn(), elapsed_seconds=10, awaiting=awaiting
        ).blocks[0]["tasks"]
        return tasks[0]

    assert now("approval") == {
        "task_id": "switch-now",
        "title": "Waiting for approval",
        "status": "in_progress",
    }
    assert now("answer") == {
        "task_id": "switch-now",
        "title": "Waiting for an answer",
        "status": "in_progress",
    }


def test_a_lone_running_subagent_is_named_on_the_now_card() -> None:
    described = [_subagent("a1", "Reviewer", description="Review the diff")]
    titled = [_call("d1", title="ls"), _subagent("a1", "Check the docs")]

    assert _tasks(described, _turn())[0] == {
        "task_id": "switch-now",
        "title": "Running a sub-agent: Review the diff",
        "status": "in_progress",
    }
    assert _tasks(titled, _turn())[0] == {
        "task_id": "switch-now",
        "title": "Running a sub-agent: Check the docs",
        "status": "in_progress",
    }


def test_with_nothing_open_the_now_card_says_thinking_or_writing() -> None:
    writing = _item(
        itemId="reply",
        kind="assistant-message",
        title="",
        text="So",
        status="in-progress",
    )

    assert _tasks([_call("d1", title="ls")], _turn())[0]["title"] == "Thinking"
    assert _tasks([writing], _turn())[0]["title"] == "Writing the reply"

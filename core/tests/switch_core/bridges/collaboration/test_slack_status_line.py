"""What a Slack reader sees of an agent at work: the header of the status,
and the cards behind it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.collaboration.session.renderers import format_clock
from switch_core.bridges.collaboration.session.renderers.slack import (
    at_work,
    render_activity_plan,
    render_activity_stream,
    status_line,
)
from switch_core.session_activity.bridge_turns import status_state
from switch_core.session_activity.publisher import (
    AgentSessionActivityPublisher,
    _TurnDrawn,
)
from switch_core.sessions.contract import Item, TurnUpsert

from .session_fixtures import _item


def _call(item_id: str, **fields: object) -> Item:
    return _item(itemId=item_id, **fields)


def _open(item_id: str, **fields: object) -> Item:
    return _call(item_id, status="in-progress", **fields)


def _subagent(item_id: str, title: str, status: str = "in-progress") -> Item:
    return _item(itemId=item_id, subagent=True, status=status, title=title)


def _steered(item_id: str) -> Item:
    return _item(
        itemId=item_id,
        kind="user-message",
        title="",
        text="also this",
        delivery="steered",
    )


def _turn(status: str = "running", **fields: object) -> TurnUpsert:
    return TurnUpsert.model_validate(
        {
            "type": "turn.upsert",
            "turnId": "turn",
            "status": status,
            "commandId": None,
            **fields,
        }
    )


def _shell(task_id: str, description: str) -> dict[str, str]:
    return {"taskId": task_id, "description": description, "kind": "shell"}


def _plan(
    items: list[Item],
    turn: TurnUpsert,
    *,
    elapsed: float | None = 10,
    seconds: dict[str, float] | None = None,
    finished: tuple[str, ...] = (),
) -> dict[str, Any]:
    [plan] = [
        block
        for block in render_activity_plan(
            items,
            turn,
            elapsed_seconds=elapsed,
            finished_order=finished,
            step_seconds=seconds or {},
        ).blocks
        if block["type"] == "plan"
    ]
    return plan


def _header(items: list[Item], turn: TurnUpsert, **kwargs: Any) -> str:
    return _plan(items, turn, **kwargs)["title"]


def _cards(items: list[Item], turn: TurnUpsert, **kwargs: Any) -> list[tuple[str, str]]:
    return [
        (card["title"], card["status"])
        for card in _plan(items, turn, **kwargs)["tasks"]
    ]


def _card(items: list[Item], turn: TurnUpsert, task_id: str, **kwargs: Any) -> Any:
    [card] = [
        card
        for card in _plan(items, turn, **kwargs)["tasks"]
        if card["task_id"] == task_id
    ]
    return card


def _listed(card: dict[str, Any]) -> list[str]:
    """The lines a card opens to."""
    [section] = card["details"]["elements"]
    [piece] = section["elements"]
    return piece["text"].split("\n")


# ── The header ───────────────────────────────────────────────────────────────


def test_a_turn_that_has_done_nothing_yet_is_thinking() -> None:
    assert _header([], _turn()) == "Thinking"


def test_a_turn_waiting_on_a_person_says_so() -> None:
    plan = render_activity_plan([], _turn(), elapsed_seconds=10, awaiting="approval")
    assert plan.blocks[0]["title"] == "Waiting for approval"


@pytest.mark.parametrize(
    ("awaiting", "said"),
    [("approval", "Waiting for approval"), ("answer", "Waiting for an answer")],
)
def test_waiting_on_a_person_says_so_over_the_call_that_waits(
    awaiting: str, said: str
) -> None:
    items = [_open("c1", tool="Bash", title="rm -rf build", description="Clean up")]
    plan = render_activity_plan(items, _turn(), elapsed_seconds=10, awaiting=awaiting)
    assert plan.blocks[0]["title"] == said
    assert status_line(items, _turn(), elapsed_seconds=10, awaiting=awaiting) == said


def test_the_header_is_the_running_task_in_the_agents_words() -> None:
    items = [_open("c1", tool="Bash", title="npm test", description="Run the tests")]
    assert _header(items, _turn()) == "Run the tests"


def test_a_task_running_a_minute_says_so_in_whole_minutes() -> None:
    items = [_open("c1", description="Run the tests")]
    assert _header(items, _turn(), seconds={"c1": 59}) == "Run the tests"
    assert _header(items, _turn(), seconds={"c1": 135}) == "Run the tests · 2m"


def test_a_call_the_agent_did_not_describe_is_named_by_its_tool() -> None:
    assert _header([_open("c1", tool="Grep")], _turn()) == "Searching files"
    assert (
        _header([_open("c1", tool="mcp__atlassian__getJiraIssue")], _turn())
        == "Atlassian: get jira issue"
    )
    assert _header([_open("c1")], _turn()) == "Running a tool call"


def test_a_background_task_says_it_is_waiting_and_for_how_long() -> None:
    items = [_call("c1", description="Nightly build")]
    turn = _turn(background=[_shell("b1", "Nightly build")])
    assert _header(items, turn, seconds={"c1": 20}) == "Nightly build · Waiting"
    assert _header(items, turn, seconds={"c1": 150}) == "Nightly build · 2m · Waiting"


def test_the_header_prefers_a_foreground_task_and_counts_the_rest() -> None:
    items = [
        _call("c1", description="Nightly build"),
        _open("c2", description="Run the tests"),
    ]
    turn = _turn(background=[_shell("b1", "Nightly build")])
    assert _header(items, turn) == "Run the tests · 1 more"


def test_of_several_foreground_tasks_the_newest_leads() -> None:
    items = [_open("c1", description="Lint"), _open("c2", description="Test")]
    assert _header(items, _turn()) == "Test · 1 more"


def test_a_finished_turn_with_work_in_the_background_names_that_work() -> None:
    items = [_call("c1", description="Nightly build")]
    turn = _turn("completed", background=[_shell("b1", "Nightly build")])
    assert _header(items, turn) == "Nightly build · Waiting"


def test_an_ended_turn_says_where_it_got_to() -> None:
    assert _header([_call("c1")], _turn("completed"), elapsed=30).startswith("Worked")


# ── The cards ────────────────────────────────────────────────────────────────


def test_a_lone_task_is_its_own_card_with_nothing_to_open() -> None:
    items = [
        _call("c0", description="Nightly build"),
        _call("d1", description="Lint the sources"),
        _open("c2", description="Run the tests"),
    ]
    turn = _turn(background=[_shell("b1", "Nightly build")])
    plan = _plan(items, turn)
    assert [card["title"] for card in plan["tasks"]] == [
        "Nightly build · Waiting",
        "Lint the sources · OK",
        "Started less than a minute ago · 3 tasks",
    ]
    assert not any("details" in card for card in plan["tasks"])


def test_several_tasks_are_counted_and_open_to_the_list_newest_first() -> None:
    items = [
        _call("d1", description="Lint"),
        _call("d2", description="Type-check"),
        _open("c1", description="Build the docs"),
        _open("c2", description="Bundle assets"),
        _open("c3", description="Run the tests"),
    ]
    assert _cards(items, _turn()) == [
        ("2 more running tasks", "in_progress"),
        ("2 completed tasks", "complete"),
        ("Started less than a minute ago · 5 tasks", "in_progress"),
    ]
    assert _listed(_card(items, _turn(), "switch-running")) == [
        "Bundle assets",
        "Build the docs",
    ]
    assert _listed(_card(items, _turn(), "switch-done")) == [
        "Type-check · OK",
        "Lint · OK",
    ]


@pytest.mark.parametrize(
    ("took", "said"),
    [
        (4.9, "Lint · OK"),
        (23, "Lint · OK · 23s"),
        (60, "Lint · OK · 1m00s"),
        (83, "Lint · OK · 1m23s"),
    ],
)
def test_a_finished_task_says_how_long_it_took_from_five_seconds(
    took: float, said: str
) -> None:
    items = [_call("d1", description="Lint")]
    assert _card(items, _turn(), "switch-done", seconds={"d1": took})["title"] == said


def test_a_task_that_did_not_simply_finish_says_how_it_ended() -> None:
    items = [
        _call("d1", description="Lint", status="failed"),
        _call("d2", description="Deploy", status="declined"),
    ]
    assert _listed(_card(items, _turn(), "switch-done")) == [
        "Deploy · Declined",
        "Lint · Failed",
    ]


def test_a_call_left_open_when_the_turn_stopped_is_unfinished() -> None:
    items = [_open("c1", description="Run the tests")]
    card = _card(items, _turn("interrupted"), "switch-done")
    assert card["title"] == "Run the tests · Unfinished"


def test_done_tasks_are_listed_in_the_order_they_finished() -> None:
    items = [
        _call("d1", description="First started"),
        _call("d2", description="Second started"),
        _call("d3", description="Third started"),
    ]
    card = _card(items, _turn(), "switch-done", finished=("d2", "d3", "d1"))
    assert _listed(card) == [
        "First started · OK",
        "Third started · OK",
        "Second started · OK",
    ]


def test_a_long_list_shows_the_newest_and_counts_the_rest() -> None:
    items = [_call(f"d{index}", description=f"Step {index}") for index in range(35)]
    lines = _listed(_card(items, _turn(), "switch-done"))
    assert len(lines) == 31
    assert lines[0] == "Step 34 · OK"
    assert lines[-1] == "5 earlier not shown"


def test_no_command_or_output_is_shown() -> None:
    items = [
        _open("c1", tool="Bash", title="rm -rf build && make", text="secret output"),
        _call("d1", tool="Bash", title="cat ~/.netrc", text="more output"),
    ]
    drawn = str(_plan(items, _turn()))
    assert "rm -rf" not in drawn
    assert "netrc" not in drawn
    assert "output" not in drawn
    assert _header(items, _turn()) == "Running a command"


def test_a_background_job_is_listed_once_while_the_call_that_started_it_is_open() -> (
    None
):
    items = [_open("c1", description="Nightly build")]
    turn = _turn(background=[_shell("b1", "Nightly build")])
    assert _header(items, turn) == "Nightly build · Waiting"
    assert _cards(items, turn) == [
        ("Started less than a minute ago · 1 task", "in_progress")
    ]


def test_a_background_job_is_done_once_it_ends() -> None:
    items = [_call("c1", description="Nightly build")]
    assert _cards(items, _turn(background=[])) == [
        ("Nightly build · OK", "complete"),
        ("Started less than a minute ago · 1 task", "in_progress"),
    ]


# ── Quick posts and reads of the conversation ────────────────────────────────


@pytest.mark.parametrize(
    "tool",
    ["post_message", "send_targeted_message", "send_attachment", "read_context"],
)
def test_a_quick_post_or_read_of_the_conversation_is_left_out(tool: str) -> None:
    quick = [_call("d1", tool=f"mcp__switch__{tool}")]
    assert _cards(quick, _turn(), seconds={"d1": 2}) == [
        ("Started less than a minute ago", "in_progress")
    ]
    assert _header([_open("c1", tool=f"mcp__switch__{tool}")], _turn()) == "Thinking"


def test_a_slow_post_is_shown() -> None:
    items = [_call("d1", tool="mcp__switch__post_message")]
    card = _card(items, _turn(), "switch-done", seconds={"d1": 6})
    assert card["title"] == "Posted to the room · OK · 6s"


def test_other_switch_calls_are_shown_however_quick() -> None:
    items = [_call("d1", tool="mcp__switch__list_rooms")]
    card = _card(items, _turn(), "switch-done", seconds={"d1": 1})
    assert card["title"] == "Listed its rooms · OK"


# ── The turn's own card ──────────────────────────────────────────────────────


def test_the_last_card_counts_the_turns_time_messages_tokens_and_tasks() -> None:
    items = [_steered("m1"), _steered("m2"), _call("d1", description="Lint")]
    turn = _turn(outputTokens=12_345)
    assert _card(items, turn, "switch-turn", elapsed=30)["title"] == (
        "Started less than a minute ago · Replying to 3 messages · 1 task"
    )
    assert _card(items, turn, "switch-turn", elapsed=150)["title"] == (
        "2m · Replying to 3 messages · 12.3k tokens · 1 task"
    )


def test_the_last_card_spins_while_live_and_says_how_long_it_took_once_ended() -> None:
    assert _card([], _turn(), "switch-turn", elapsed=90)["status"] == "in_progress"
    ended = _card([], _turn("completed"), "switch-turn", elapsed=90)
    assert ended == {"task_id": "switch-turn", "title": "Took 1m", "status": "complete"}


def test_the_last_card_keeps_spinning_while_background_work_carries_on() -> None:
    turn = _turn("completed", background=[_shell("b1", "Nightly build")])
    assert _card([], turn, "switch-turn")["status"] == "in_progress"


# ── Both transports agree ────────────────────────────────────────────────────


def test_a_stream_draws_the_same_plan_in_its_first_slot() -> None:
    items = [_call("d1", description="Lint"), _open("c1", description="Test")]
    streamed = render_activity_stream(items, _turn(), elapsed_seconds=10)
    [plan] = [block for block in streamed.blocks if block["type"] == "plan"]
    posted = _plan(items, _turn())
    assert plan["block_id"] == "switch-steps-top"
    assert {key: plan[key] for key in posted} == posted
    assert streamed.title == "Test"


# ── What is at work, for spacing redraws ─────────────────────────────────────


def test_at_work_counts_the_tasks_and_says_whether_one_is_in_the_foreground() -> None:
    background = _turn(background=[_shell("b1", "Nightly build")])
    built = [_call("c0", description="Nightly build")]
    assert at_work([], _turn(), ()) == (0, False)
    assert at_work(built, background, ()) == (1, False)
    assert at_work([*built, _open("c1")], background, ()) == (2, True)


def _publisher(spacing: float | None) -> AgentSessionActivityPublisher:
    publisher = AgentSessionActivityPublisher.__new__(AgentSessionActivityPublisher)
    publisher._adapter = SimpleNamespace(status_spacing_seconds=spacing)  # type: ignore[assignment]
    return publisher


def test_a_redraw_waits_out_the_spacing_unless_more_comes_to_be_at_work() -> None:
    drawn = _TurnDrawn()
    drawn.redrawn_at = datetime.now(UTC) - timedelta(seconds=4)
    drawn.at_work = (1, False)
    publisher = _publisher(10.0)

    assert 5.5 < publisher._spacing_left(drawn, (1, False)) <= 6
    assert 5.5 < publisher._spacing_left(drawn, (0, False)) <= 6
    assert publisher._spacing_left(drawn, (1, True)) == 0
    assert publisher._spacing_left(drawn, (2, False)) == 0


def test_the_first_draw_and_a_platform_with_no_spacing_never_wait() -> None:
    assert _publisher(10.0)._spacing_left(_TurnDrawn(), (0, False)) == 0
    drawn = _TurnDrawn()
    drawn.redrawn_at = datetime.now(UTC)
    assert _publisher(None)._spacing_left(drawn, (0, False)) == 0


# ── Bits ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("seconds", "said"),
    [
        (0, "0s"),
        (45, "45s"),
        (135, "2m 15s"),
        (720, "12m"),
        (3900, "1h 5m"),
        (7200, "2h"),
    ],
)
def test_a_clock_reading_is_said_the_way_a_reader_says_it(
    seconds: int, said: str
) -> None:
    assert format_clock(seconds) == said


def test_the_text_status_reads_like_the_header() -> None:
    items = [_open("c1", description="Run the tests")]
    assert status_line(items, _turn(), elapsed_seconds=130, awaiting=None) == (
        "Run the tests · 2m"
    )
    assert (
        status_line([], _turn("completed"), elapsed_seconds=10, awaiting=None) is None
    )


def test_background_work_changing_redraws_the_status() -> None:
    view = SimpleNamespace(turn=_turn(background=[_shell("b1", "Build")]), items=[])
    state = dict(
        elapsed_seconds=10,
        interrupt_turn_id=None,
        clock_redraws=False,
        clock_seconds=60.0,
        clock_until=None,
        closed_by_platform=False,
        awaiting=None,
    )
    before = status_state(view, **state)  # type: ignore[arg-type]
    view.turn = _turn(background=[])
    assert status_state(view, **state) != before  # type: ignore[arg-type]

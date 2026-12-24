"""What a Slack reader sees of an agent at work: the header of the status,
and the cards behind it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.collaboration.session.renderers import format_clock
from switch_core.bridges.collaboration.session.renderers.slack import (
    _task_id,
    render_activity_plan,
    render_activity_stream,
    status_line,
)
from switch_core.session_activity.bridge_turns import status_state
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
) -> dict[str, Any]:
    [plan] = [
        block
        for block in render_activity_plan(
            items,
            turn,
            elapsed_seconds=elapsed,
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


def _card(items: list[Item], turn: TurnUpsert, item_id: str, **kwargs: Any) -> Any:
    [card] = [
        card
        for card in _plan(items, turn, **kwargs)["tasks"]
        if card["task_id"] in (item_id, _task_id(item_id))
    ]
    return card


def _said(item_id: str, text: str, status: str = "completed") -> Item:
    return _item(
        itemId=item_id, kind="assistant-message", title="", text=text, status=status
    )


def _listed(card: dict[str, Any]) -> list[str]:
    """The lines a card opens to."""
    [section] = card["details"]["elements"]
    [piece] = section["elements"]
    return piece["text"].split("\n")


# ── The header ───────────────────────────────────────────────────────────────


def test_a_turn_that_has_done_nothing_yet_is_thinking() -> None:
    assert _header([], _turn()) == "Thinking"


def test_a_turn_writing_its_reply_says_so() -> None:
    items = [_call("d1", description="Lint"), _said("s1", "Done.", "in-progress")]
    assert _header(items, _turn()) == "Writing the reply"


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


def test_the_header_is_the_running_step_in_the_agents_words() -> None:
    items = [_open("c1", tool="Bash", title="npm test", description="Run the tests")]
    assert _header(items, _turn()) == "Run the tests"


def test_a_call_the_agent_did_not_describe_is_named_by_what_it_called() -> None:
    assert _header([_open("c1", tool="Bash", title="npm test")], _turn()) == "npm test"


def test_a_host_that_reports_only_a_title_shows_the_full_command() -> None:
    """A host from before descriptions and tool names sends a call's command
    as its title and nothing else."""
    command = "cd repo && uv run pytest core/tests -q"
    running = [_open("c1", title=command)]
    assert _header(running, _turn()) == command
    assert _cards(running, _turn()) == [(command, "in_progress")]
    done = [_call("c1", title=command)]
    assert _card(done, _turn(), "c1", seconds={"c1": 74})["title"] == (
        f"{command} · OK · 1m14s"
    )


def test_such_a_host_naming_a_switch_tool_by_its_bare_name_is_put_in_words() -> None:
    items = [_call("d1", title="mcp__switch__post_message")]
    assert _card(items, _turn(), "d1")["title"] == "Posted to the room · OK"
    other = [_open("c1", title="mcp__atlassian__getJiraIssue")]
    assert _header(other, _turn()) == "Atlassian: get jira issue"


def test_a_call_with_neither_is_named_by_its_tool() -> None:
    assert _header([_open("c1", tool="Grep", title="")], _turn()) == "Searching files"
    assert _header([_open("c1", title="")], _turn()) == "Running a tool call"


def test_the_header_times_the_whole_turn_not_the_step() -> None:
    items = [_open("c1", description="Run the tests")]
    assert _header(items, _turn(), elapsed=59, seconds={"c1": 500}) == "Run the tests"
    assert (
        _header(items, _turn(), elapsed=135, seconds={"c1": 5}) == "Run the tests · 2m"
    )


def test_of_several_steps_at_work_the_newest_leads_and_none_is_counted() -> None:
    items = [_open("c1", description="Lint"), _open("c2", description="Test")]
    assert _header(items, _turn()) == "Test"


def test_a_subagent_at_work_is_named_as_one() -> None:
    items = [_subagent("a1", "Review the diff")]
    assert _header(items, _turn()) == "Sub-agent: Review the diff"


def test_a_finished_turn_with_work_in_the_background_names_that_work() -> None:
    items = [_call("c1", description="Nightly build")]
    turn = _turn("completed", background=[_shell("b1", "Nightly build")])
    assert _header(items, turn) == "Nightly build"


def test_an_ended_turn_says_where_it_got_to() -> None:
    assert _header([_call("c1")], _turn("completed"), elapsed=30).startswith("Worked")


# ── The cards ────────────────────────────────────────────────────────────────


def test_the_turn_is_one_flat_list_in_the_order_it_happened() -> None:
    items = [
        _call("d1", description="Lint the sources"),
        _said("s1", "Lint is clean, running the tests."),
        _subagent("a1", "Review the diff"),
        _open("c1", description="Run the tests"),
    ]
    plan = _plan(items, _turn())
    assert [(card["title"], card["status"]) for card in plan["tasks"]] == [
        ("Lint the sources · OK", "complete"),
        ("❝ Lint is clean, running the tests.", "complete"),
        ("Sub-agent: Review the diff", "in_progress"),
        ("Run the tests", "in_progress"),
    ]


def test_a_step_at_work_spins_and_has_no_icon_in_the_way() -> None:
    items = [_open("c1", description="Run the tests"), _subagent("a1", "Review")]
    for card in _plan(items, _turn())["tasks"]:
        assert card["status"] == "in_progress"
        assert "icon" not in card


def test_what_the_agent_said_is_kept_whole_behind_its_card() -> None:
    card = _card([_said("s1", "First line.\n\nSecond line.")], _turn(), "s1")
    assert card["hide_title"] is True
    assert _listed(card) == ["First line.", "", "Second line."]


def test_a_step_at_work_says_how_long_it_has_run_in_whole_minutes() -> None:
    items = [_open("c1", description="Run the tests")]
    assert _card(items, _turn(), "c1", seconds={"c1": 59})["title"] == "Run the tests"
    assert (
        _card(items, _turn(), "c1", seconds={"c1": 135})["title"]
        == "Run the tests · 2m"
    )


@pytest.mark.parametrize(
    ("took", "said"),
    [
        (4.9, "Lint · OK"),
        (23, "Lint · OK · 23s"),
        (60, "Lint · OK · 1m00s"),
        (83, "Lint · OK · 1m23s"),
    ],
)
def test_a_finished_step_says_how_long_it_took_from_five_seconds(
    took: float, said: str
) -> None:
    items = [_call("d1", description="Lint")]
    assert _card(items, _turn(), "d1", seconds={"d1": took})["title"] == said


def test_a_step_that_did_not_simply_finish_says_how_it_ended() -> None:
    items = [
        _call("d1", description="Lint", status="failed"),
        _call("d2", description="Deploy", status="declined"),
        _subagent("a1", "Review", status="declined"),
    ]
    assert _cards(items, _turn())[:3] == [
        ("Lint · Failed", "complete"),
        ("Deploy · Declined", "complete"),
        ("Sub-agent: Review · Stopped", "complete"),
    ]


def test_a_call_left_open_when_the_turn_stopped_is_unfinished() -> None:
    items = [_open("c1", description="Run the tests")]
    card = _card(items, _turn("interrupted"), "c1")
    assert (card["title"], card["status"]) == ("Run the tests · Unfinished", "complete")


def test_a_step_is_one_line_that_opens_to_nothing() -> None:
    items = [
        _call("d1", tool="Bash", title="npm test", description="Test"),
        _call("d2", title="mcp__switch__post_message"),
        _open("c1", tool="Bash", title="make"),
        _subagent("a1", "Review the diff"),
    ]
    cards = [card for card in _plan(items, _turn())["tasks"]]
    assert [card["title"] for card in cards] == [
        "Test · OK",
        "Posted to the room · OK",
        "make",
        "Sub-agent: Review the diff",
    ]
    assert not any("details" in card for card in cards)


def test_a_step_carrying_tool_details_opens_to_them_whole() -> None:
    text = "Input: $ npm test *_spec\nOutput:\n3 passed"
    items = [
        _call("d1", tool="Bash", title="npm test", text=text, description="Test"),
        _open("c1", tool="Bash", title="make", text="Output:\nbuilding"),
    ]
    done, running = _plan(items, _turn())["tasks"]
    assert _listed(done) == text.split("\n")
    assert _listed(running) == ["Output:", "building"]


def test_between_two_calls_a_last_card_keeps_the_status_spinning() -> None:
    items = [_call("d1", description="Lint")]
    assert _cards(items, _turn()) == [
        ("Lint · OK", "complete"),
        ("Thinking", "in_progress"),
    ]


def test_a_step_at_work_needs_no_extra_card() -> None:
    assert _cards([_open("c1", description="Test")], _turn()) == [
        ("Test", "in_progress")
    ]


def test_an_ended_turn_with_no_steps_still_draws_one_card() -> None:
    [card] = _plan([], _turn("completed"), elapsed=90)["tasks"]
    assert card["status"] == "complete"
    assert card["title"] == _header([], _turn("completed"), elapsed=90)


def test_a_long_turn_keeps_its_newest_steps_and_says_what_it_dropped() -> None:
    items = [_call(f"d{index}", description=f"Step {index}") for index in range(60)]
    plan = _plan(items, _turn("completed"))
    assert len(plan["tasks"]) == 50
    assert [card["title"] for card in plan["tasks"][:2]] == [
        "11 earlier steps not shown",
        "Step 11 · OK",
    ]
    assert "not shown" not in plan["title"]


def test_switch_calls_are_listed_like_any_other() -> None:
    items = [_call("d1", tool="mcp__switch__post_message", title="")]
    card = _card(items, _turn(), "d1", seconds={"d1": 1})
    assert card["title"] == "Posted to the room · OK"


# ── Work left in the background ──────────────────────────────────────────────


def test_a_call_whose_work_runs_on_in_the_background_keeps_spinning() -> None:
    items = [
        _call("c0", description="Nightly build"),
        _call("d1", description="Lint the sources"),
    ]
    turn = _turn(background=[_shell("b1", "Nightly build")])
    assert _cards(items, turn, seconds={"c0": 150}) == [
        ("Nightly build · 2m", "in_progress"),
        ("Lint the sources · OK", "complete"),
    ]
    assert _header(items, turn) == "Nightly build"


def test_a_background_job_is_done_once_it_ends() -> None:
    items = [_call("c1", description="Nightly build")]
    assert _cards(items, _turn("completed", background=[])) == [
        ("Nightly build · OK", "complete"),
    ]


def test_a_background_job_no_call_here_started_gets_its_own_card() -> None:
    turn = _turn("completed", background=[_shell("b1", "Nightly build")])
    assert _cards([], turn) == [("Nightly build", "in_progress")]


def test_a_subagent_outliving_its_turn_keeps_spinning() -> None:
    items = [_subagent("a1", "Review the diff")]
    assert _cards(items, _turn("completed")) == [
        ("Sub-agent: Review the diff", "in_progress")
    ]
    assert _header(items, _turn("completed")) == "Sub-agent: Review the diff"


def test_unnamed_calls_and_background_tasks_do_not_fail_or_claim_each_other() -> None:
    unnamed_call = _open("c1").model_copy(update={"title": None, "description": None})
    assert _header([unnamed_call], _turn()) == "Running a tool call"
    assert _cards([unnamed_call], _turn()) == [("Running a tool call", "in_progress")]
    assert (
        status_line([unnamed_call], _turn(), elapsed_seconds=10, awaiting=None)
        == "Running a tool call"
    )
    assert (
        render_activity_stream([unnamed_call], _turn()).title == "Running a tool call"
    )

    unnamed_subagent = _subagent("a1", "").model_copy(
        update={"title": None, "description": None}
    )
    assert _header([unnamed_subagent], _turn("completed")) == "Sub-agent: untitled"
    assert _cards([unnamed_subagent], _turn("completed")) == [
        ("Sub-agent: untitled", "in_progress")
    ]

    unnamed_done = _call("d1", tool="Bash").model_copy(
        update={"title": None, "description": None}
    )
    unnamed_bg = _turn("completed").model_copy(
        update={
            "background": [
                SimpleNamespace(task_id="b1", description=None, kind="shell")
            ]
        }
    )
    assert _header([unnamed_done], unnamed_bg) == "Background task"
    assert _cards([unnamed_done], unnamed_bg) == [
        ("Ran a command · OK", "complete"),
        ("Background task", "in_progress"),
    ]


# ── Both transports agree ────────────────────────────────────────────────────


def test_a_stream_draws_the_same_plan_in_its_first_slot() -> None:
    items = [_call("d1", description="Lint"), _open("c1", description="Test")]
    streamed = render_activity_stream(items, _turn(), elapsed_seconds=10)
    [plan] = [block for block in streamed.blocks if block["type"] == "plan"]
    posted = _plan(items, _turn())
    assert plan["block_id"] == "switch-steps-top"
    assert {key: plan[key] for key in posted} == posted
    assert streamed.title == "Test"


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

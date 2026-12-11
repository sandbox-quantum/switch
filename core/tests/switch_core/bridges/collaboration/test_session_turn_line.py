"""The one-line turn status, for a platform whose status sits in the channel."""

from __future__ import annotations

from switch_core.bridges.collaboration.session.renderers import MARKDOWN
from switch_core.bridges.collaboration.session.renderers.neutral import turn_line
from switch_core.sessions.contract import Item, TurnUpsert

from .session_fixtures import _item, _turn


def _line(
    items: list[Item],
    turn: TurnUpsert,
    *,
    clock: str | None = "3s",
    limit: int = 2000,
    awaiting: str | None = None,
) -> str:
    return turn_line(
        items,
        turn,
        markup=MARKDOWN,
        escape=lambda text: text,
        limit=limit,
        clock=clock,
        awaiting=awaiting,
    )


def test_a_turn_with_nothing_running_is_thinking() -> None:
    said = _item(kind="assistant-message", title="", text="Looking now.")

    assert _line([said], _turn("running")) == "Thinking… (3s)"


def test_the_call_running_now_is_named_by_its_command() -> None:
    done = _item(itemId="a", title="ls", status="completed")
    running = _item(
        itemId="b", title="nproc && cat /proc/loadavg", status="in-progress"
    )

    assert (
        _line([done, running], _turn("running"), clock="30s")
        == "Running `nproc && cat /proc/loadavg` (30s)"
    )


def test_a_long_command_is_cut_and_kept_on_one_line() -> None:
    command = "for f in *.py; do\n  python -m black $f\ndone && " + "x" * 200
    running = _item(title=command, status="in-progress")

    line = _line([running], _turn("running"))

    assert "\n" not in line
    assert line.startswith("Running `for f in *.py; do python -m black $f done")
    assert "…`" in line
    assert len(line) < 90


def test_a_running_subagent_says_so() -> None:
    child = _item(
        title="Explore the Discord adapter", subagent=True, status="in-progress"
    )

    assert (
        _line([child], _turn("running"), clock="45s")
        == "Running subagent: Explore the Discord adapter (45s)"
    )


def test_a_queued_turn_shows_no_clock() -> None:
    assert _line([], _turn("queued")) == "Queued: waiting for the agent to start"


def test_a_turn_queued_behind_another_says_when_it_starts() -> None:
    waiting = _item(kind="user-message", title="", text="next", delivery="queued")

    assert (
        _line([waiting], _turn("queued")) == "Queued: starts when the current turn ends"
    )


def test_each_ending_is_said_in_a_word() -> None:
    assert _line([], _turn("completed"), clock="1m 5s") == "Done (1m 5s)"
    assert _line([], _turn("interrupted"), clock="40s") == "Stopped (40s)"
    assert _line([], _turn("error"), clock="12s") == "Failed (12s)"


def test_calls_that_went_wrong_are_counted_after_the_ending() -> None:
    calls = [
        _item(itemId="a", status="failed"),
        _item(itemId="b", status="declined"),
        _item(itemId="c", status="declined"),
        _item(itemId="d", status="completed"),
    ]

    assert (
        _line(calls, _turn("completed"), clock="2m 0s")
        == "Done (2m 0s) · 1 tool call failed · 2 tool calls declined"
    )


def test_a_turn_nothing_measured_shows_no_brackets() -> None:
    assert _line([], _turn("running"), clock=None) == "Thinking…"
    assert _line([], _turn("completed"), clock=None) == "Done"


def test_a_command_holding_backticks_cannot_close_its_own_code_span() -> None:
    running = _item(title="echo `date`", status="in-progress")

    assert _line([running], _turn("running")) == "Running `` echo `date` `` (3s)"


def test_a_call_waiting_on_permission_is_not_said_to_be_running() -> None:
    """The host marks the call in progress while it waits to be allowed, so
    the line would otherwise announce a command nobody has approved yet."""
    waiting = _item(title="ping -c 20 1.1.1.1", status="in-progress")

    assert (
        _line([waiting], _turn("running"), clock="5s", awaiting="approval")
        == "Waiting for approval (5s)"
    )
    assert (
        _line([], _turn("running"), clock="5s", awaiting="answer")
        == "Waiting for an answer (5s)"
    )

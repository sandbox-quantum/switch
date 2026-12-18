"""The status left behind on an agent's earlier post once it posted again."""

from __future__ import annotations

from switch_core.bridges.collaboration.session.renderers import DISMISS_ACTION
from switch_core.bridges.collaboration.session.renderers.slack import (
    render_activity_plan,
    render_left_status,
)
from switch_core.sessions.contract import TurnUpsert

from .session_fixtures import _item


def _turn(status: str) -> TurnUpsert:
    return TurnUpsert.model_validate(
        {"type": "turn.upsert", "turnId": "turn", "status": status, "commandId": None}
    )


def _running_tool() -> list:
    return [_item(itemId="tool-1", status="in-progress", title="Run the tests")]


def test_a_running_turns_left_status_says_it_continued_below_and_reads_as_done():
    left = render_left_status(
        _running_tool(),
        _turn("running"),
        elapsed_seconds=12,
        finished_order=(),
        step_seconds={},
    )

    plan, control = left.blocks
    assert plan["type"] == "plan"
    assert plan["title"] == "Continued below"
    assert plan["tasks"]
    assert all(task["status"] != "in_progress" for task in plan["tasks"])
    assert left.text == "Continued below"
    [button] = control["elements"]
    assert button["action_id"] == DISMISS_ACTION
    assert button["text"]["text"] == "Dismiss"
    assert button["value"] == "turn"
    assert "style" not in button


def test_an_ended_turns_left_status_keeps_how_it_ended():
    live = render_activity_plan(
        _running_tool(), _turn("error"), elapsed_seconds=12, interrupt_turn_id=None
    )
    left = render_left_status(
        _running_tool(),
        _turn("error"),
        elapsed_seconds=12,
        finished_order=(),
        step_seconds={},
    )

    assert left.blocks[0]["title"] == live.blocks[0]["title"]
    assert left.blocks[0]["title"] != "Continued below"


def test_the_left_status_sits_where_the_stop_control_did():
    live = render_activity_plan(
        _running_tool(), _turn("running"), elapsed_seconds=12, interrupt_turn_id="turn"
    )
    left = render_left_status(
        _running_tool(),
        _turn("running"),
        elapsed_seconds=12,
        finished_order=(),
        step_seconds={},
    )

    assert [block.get("block_id") for block in left.blocks] == [
        block.get("block_id") for block in live.blocks
    ]

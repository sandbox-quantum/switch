"""The status left behind on an agent's earlier post once it posted again."""

from __future__ import annotations

import pytest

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


def test_a_running_turns_left_status_is_one_quiet_line_with_no_stop():
    left = render_left_status(
        _running_tool(),
        _turn("running"),
        elapsed_seconds=12,
        finished_order=(),
        step_seconds={},
    )

    assert left.blocks == [
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": "Continuing below"}],
        }
    ]
    assert left.text == "Continuing below"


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

    [line] = left.blocks
    assert line["type"] == "context"
    assert line["elements"][0]["text"] == live.blocks[0]["title"]
    assert left.text != "Continuing below"


@pytest.mark.parametrize(
    ("seconds", "said"),
    [
        (7, "Stopped after 7s"),
        (83, "Stopped after 1m23s"),
        (120, "Stopped after 2m00s"),
    ],
)
def test_a_stopped_turn_leaves_one_quiet_line_saying_how_long_it_ran(seconds, said):
    stopped = render_activity_plan(
        _running_tool(), _turn("interrupted"), elapsed_seconds=seconds
    )

    assert stopped.blocks == [
        {"type": "context", "elements": [{"type": "mrkdwn", "text": said}]}
    ]
    assert stopped.text == said

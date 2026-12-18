"""What a stopped turn leaves on Slack."""

from __future__ import annotations

import pytest

from switch_core.bridges.collaboration.session.renderers.slack import (
    render_activity_plan,
)
from switch_core.sessions.contract import TurnUpsert

from .session_fixtures import _item


def _turn(status: str) -> TurnUpsert:
    return TurnUpsert.model_validate(
        {"type": "turn.upsert", "turnId": "turn", "status": status, "commandId": None}
    )


def _running_tool() -> list:
    return [_item(itemId="tool-1", status="in-progress", title="Run the tests")]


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

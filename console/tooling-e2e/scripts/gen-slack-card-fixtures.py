"""Generate golden Slack status-card fixtures from Switch's real `render_activity`
(`core/switch_core/bridges/collaboration/session/renderers/slack.py`) so
`SlackPlatform.parseSlackStatusCard` is tested against real renderer output.

Run from the repo root:
    uv run --project core python console/tooling-e2e/scripts/gen-slack-card-fixtures.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from switch_core.bridges.collaboration.session.renderers.slack import render_activity
from switch_core.sessions.contract import Item, TurnUpsert

REPO_ROOT = Path(__file__).resolve().parents[3]
OUT_PATH = (
    REPO_ROOT
    / "console"
    / "tooling-e2e"
    / "src"
    / "agentic"
    / "fixtures"
    / "slack-status-cards.json"
)


def _tool(item_id: str, status: str, title: str) -> Item:
    return Item(
        item_id=item_id,
        turn_id="t1",
        revision=1,
        kind="tool-activity",
        subagent=False,
        status=status,  # type: ignore[arg-type]
        title=title,
        text="",
        attachments=[],
        origin=None,
        delivery=None,
    )


def _assistant(text: str) -> Item:
    return Item(
        item_id="a1",
        turn_id="t1",
        revision=1,
        kind="assistant-message",
        subagent=False,
        status="completed",
        title="",
        text=text,
        attachments=[],
        origin=None,
        delivery=None,
    )


def build_fixtures() -> list[dict[str, Any]]:
    cases: list[tuple[str, str, list[Item], TurnUpsert, float | None]] = [
        (
            "queued",
            "queued",
            [],
            TurnUpsert(
                type="turn.upsert", turn_id="t1", status="queued", command_id=None
            ),
            None,
        ),
        (
            "running-no-tools",
            "running",
            [],
            TurnUpsert(
                type="turn.upsert", turn_id="t1", status="running", command_id=None
            ),
            2.0,
        ),
        (
            "running-with-tools",
            "running",
            [
                _tool("tool-1", "completed", "Read file"),
                _tool("tool-2", "in-progress", "Run tests"),
            ],
            TurnUpsert(
                type="turn.upsert", turn_id="t1", status="running", command_id=None
            ),
            5.0,
        ),
        (
            "completed-spoken-only",
            "completed",
            [_assistant("5432")],
            TurnUpsert(
                type="turn.upsert", turn_id="t1", status="completed", command_id=None
            ),
            3.0,
        ),
        (
            "completed-no-elapsed",
            "completed",
            [_assistant("5432")],
            TurnUpsert(
                type="turn.upsert", turn_id="t1", status="completed", command_id=None
            ),
            None,
        ),
        (
            "completed-with-tools",
            "completed",
            [_tool("tool-1", "completed", "Read file"), _assistant("5432")],
            TurnUpsert(
                type="turn.upsert", turn_id="t1", status="completed", command_id=None
            ),
            4.0,
        ),
        (
            "interrupted-no-tools",
            "interrupted",
            [],
            TurnUpsert(
                type="turn.upsert", turn_id="t1", status="interrupted", command_id=None
            ),
            1.0,
        ),
        (
            "interrupted-with-tools",
            "interrupted",
            [_tool("tool-1", "completed", "Read file")],
            TurnUpsert(
                type="turn.upsert", turn_id="t1", status="interrupted", command_id=None
            ),
            2.0,
        ),
        (
            "error-no-tools",
            "error",
            [],
            TurnUpsert(
                type="turn.upsert", turn_id="t1", status="error", command_id=None
            ),
            1.0,
        ),
        (
            "error-with-tools",
            "error",
            [_tool("tool-1", "failed", "Run tests")],
            TurnUpsert(
                type="turn.upsert", turn_id="t1", status="error", command_id=None
            ),
            2.0,
        ),
    ]
    fixtures: list[dict[str, Any]] = []
    for name, expected_state, items, turn, elapsed in cases:
        msg = render_activity(items, turn, elapsed_seconds=elapsed)
        fixtures.append(
            {
                "name": name,
                "expectedTurnState": expected_state,
                "text": msg.text,
                "blocks": msg.blocks,
            }
        )
    return fixtures


def main() -> None:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(build_fixtures(), indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()

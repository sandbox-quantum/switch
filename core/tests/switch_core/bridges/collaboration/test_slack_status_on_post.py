"""A turn's status drawn under an agent's own Slack post."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from switch_core.bridges.collaboration.adapter import TurnActivity
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
)
from switch_core.sessions.contract import TurnUpsert

POST = "C1:1.5"
WORDS = {"type": "rich_text", "block_id": "w", "elements": []}


@pytest.fixture
def adapter():
    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            workspace_id="workspace-demo",
            bot_token="xoxb-test",
            app_token="xapp-test",
        )
    )
    adapter._web_client = SimpleNamespace(
        chat_update=AsyncMock(return_value={"ok": True}),
        conversations_replies=AsyncMock(
            return_value={
                "messages": [
                    {"ts": "1.0", "text": "the thread root", "blocks": []},
                    {"ts": "1.5", "text": "the answer", "blocks": [WORDS]},
                ]
            }
        ),
    )
    return adapter


def _running() -> TurnActivity:
    turn = TurnUpsert(
        type="turn.upsert", turn_id="t1", status="running", command_id=None
    )
    return TurnActivity([], turn, 75.0, interrupt_turn_id="t1")


async def test_the_status_goes_under_the_post_and_comes_off_again(adapter):
    await adapter.show_status_on_post("C1", POST, _running())
    drawn = adapter._web_client.chat_update.await_args.kwargs
    assert drawn["ts"] == "1.5"
    assert drawn["text"] == "the answer"
    assert [block["type"] for block in drawn["blocks"]] == [
        "rich_text",
        "plan",
        "actions",
    ]

    await adapter.show_status_on_post("C1", POST, None)
    restored = adapter._web_client.chat_update.await_args.kwargs
    assert restored["blocks"] == [WORDS]
    # Read from Slack once, then remembered.
    assert adapter._web_client.conversations_replies.await_count == 1


async def test_a_status_left_by_an_earlier_process_is_not_part_of_the_post(adapter):
    adapter._web_client.conversations_replies.return_value = {
        "messages": [
            {
                "ts": "1.5",
                "text": "the answer",
                "blocks": [
                    WORDS,
                    {"type": "plan", "title": "Worked for 9s.", "tasks": []},
                    {"type": "actions", "block_id": "switch-interrupt", "elements": []},
                ],
            }
        ]
    }
    await adapter.show_status_on_post("C1", POST, None)
    assert adapter._web_client.chat_update.await_args.kwargs["blocks"] == [WORDS]


async def test_a_status_alone_is_a_post_of_the_plan_and_is_deleted_when_taken_off(
    adapter,
):
    adapter._web_client.chat_postMessage = AsyncMock(
        return_value={"ok": True, "ts": "2.0"}
    )
    adapter._web_client.chat_delete = AsyncMock(return_value={"ok": True})

    ref = await adapter.post_status("C1", "helper", _running(), None)
    posted = adapter._web_client.chat_postMessage.await_args.kwargs
    assert [block["type"] for block in posted["blocks"]] == ["plan", "actions"]

    await adapter.show_status_on_post("C1", ref, _running())
    redrawn = adapter._web_client.chat_update.await_args.kwargs
    assert redrawn["ts"] == "2.0"
    assert [block["type"] for block in redrawn["blocks"]] == ["plan", "actions"]

    await adapter.show_status_on_post("C1", ref, None)
    assert adapter._web_client.chat_delete.await_args.kwargs == {
        "channel": "C1",
        "ts": "2.0",
    }
    assert adapter._web_client.conversations_replies.await_count == 0


async def test_a_status_alone_left_by_an_earlier_process_is_deleted(adapter):
    adapter._web_client.chat_delete = AsyncMock(return_value={"ok": True})
    adapter._web_client.conversations_replies.return_value = {
        "messages": [
            {
                "ts": "1.5",
                "text": "Working…",
                "blocks": [
                    {"type": "plan", "title": "Working…", "tasks": []},
                    {"type": "actions", "block_id": "switch-interrupt", "elements": []},
                ],
            }
        ]
    }
    await adapter.show_status_on_post("C1", POST, None)
    assert adapter._web_client.chat_delete.await_args.kwargs["ts"] == "1.5"
    assert adapter._web_client.chat_update.await_count == 0

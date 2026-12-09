"""Invite buttons under Switch's own notices on Slack: drawn as the Switch app,
pressed, and greyed out once the agent is in."""

from __future__ import annotations

import asyncio
from typing import Any

from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode.request import SocketModeRequest

from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.slack.adapter import (
    SlackAdapter,
    SlackConnectionConfig,
)
from switch_core.invite_offers import INVITE_ACTION, InviteOffer

from .slack_fakes import FakeResponse, FakeWebClient

OFFERS = [
    InviteOffer(agent_id="agent-1", agent_label="Helper", message_id=None),
    InviteOffer(agent_id="agent-2", agent_label="Reviewer", message_id=None),
]


def _run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _adapter() -> tuple[SlackAdapter, FakeWebClient]:
    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="xoxb-test", app_token="xapp-test", workspace_id="T123"
        )
    )
    client = FakeWebClient()
    adapter._web_client = client  # type: ignore[assignment]
    adapter._channel_type_cache["C1"] = "channel"
    return adapter, client


def test_the_notice_is_posted_as_the_app_with_a_button_per_agent() -> None:
    adapter, client = _adapter()

    ref = _run(
        adapter.admin_invite_message(
            "C1",
            "**Helper** isn't in this room.",
            "C1:5.0",
            message_type="absent_agent",
            offers=OFFERS,
        )
    )

    assert ref == "C1:1.0"
    [posted] = client.posted
    # As the app itself: no per-message name or icon.
    assert "username" not in posted and "icon_url" not in posted
    assert posted["thread_ts"] == "5.0"
    assert posted["text"] == "*Helper* isn't in this room."
    section, actions = posted["blocks"]
    assert section == {
        "type": "section",
        "text": {"type": "mrkdwn", "text": "*Helper* isn't in this room."},
    }
    buttons = actions["elements"]
    assert [b["value"] for b in buttons] == ["agent-1", "agent-2"]
    assert [b["text"]["text"] for b in buttons] == ["Invite Helper", "Invite Reviewer"]
    # Slack wants action ids unique on a message.
    assert len({b["action_id"] for b in buttons}) == 2
    assert all(b["action_id"].startswith(f"{INVITE_ACTION}:") for b in buttons)


def test_a_notice_whose_buttons_slack_refuses_is_posted_alone() -> None:
    adapter, client = _adapter()
    calls: list[dict[str, Any]] = []

    async def refuse_blocks(**kwargs: Any) -> FakeResponse:
        calls.append(kwargs)
        if "blocks" in kwargs:
            raise SlackApiError("no", FakeResponse({"error": "invalid_blocks"}))
        return FakeResponse({"ts": "9.0"})

    client.chat_postMessage = refuse_blocks  # type: ignore[method-assign]

    ref = _run(
        adapter.admin_invite_message(
            "C1", "No agents yet.", None, message_type="no_agents", offers=OFFERS
        )
    )

    assert ref == "C1:9.0"
    assert [("blocks" in call) for call in calls] == [True, False]
    assert calls[1]["text"] == "No agents yet."


def _press_payload(action_id: str, value: str) -> dict[str, Any]:
    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": "No agents yet."}},
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "action_id": f"{INVITE_ACTION}:agent-1",
                    "value": "agent-1",
                },
                {
                    "type": "button",
                    "action_id": f"{INVITE_ACTION}:agent-2",
                    "value": "agent-2",
                },
            ],
        },
    ]
    return {
        "type": "block_actions",
        "user": {"id": "U1", "username": "alice", "name": "alice"},
        "channel": {"id": "C1"},
        "container": {"type": "message", "channel_id": "C1", "message_ts": "1.0"},
        "message": {"ts": "1.0", "text": "No agents yet.", "blocks": blocks},
        "actions": [{"type": "button", "action_id": action_id, "value": value}],
    }


class _Socket:
    async def send_socket_mode_response(self, response: Any) -> None:
        return None


def _press(
    adapter: SlackAdapter, payload: dict[str, Any], line: str | None
) -> list[InboundInteraction]:
    presses: list[InboundInteraction] = []

    async def on_press(interaction: InboundInteraction) -> None:
        presses.append(interaction)
        if line is not None:
            await adapter.settle_invite_press(interaction, line)

    async def named(_user_id: str) -> Any:
        return type("User", (), {"name": "alice", "display_name": "Alice"})()

    adapter._resolve_user_name = named  # type: ignore[method-assign]
    adapter.set_interaction_handler(on_press)
    _run(
        adapter._handle_socket_event(
            _Socket(),  # type: ignore[arg-type]
            SocketModeRequest(type="interactive", envelope_id="e1", payload=payload),
        )
    )
    return presses


def test_a_press_reads_back_as_the_invite_action_naming_the_agent() -> None:
    adapter, _ = _adapter()

    [press] = _press(
        adapter, _press_payload(f"{INVITE_ACTION}:agent-2", "agent-2"), line=None
    )

    assert press.action_id == INVITE_ACTION
    assert press.value == "agent-2"
    assert press.message_ref == "C1:1.0"
    assert press.channel_id == "C1"
    assert press.sender_id == "U1"
    assert adapter._pressed_cards == {}


def test_a_settled_press_greys_out_only_its_own_button() -> None:
    adapter, client = _adapter()

    _press(
        adapter,
        _press_payload(f"{INVITE_ACTION}:agent-1", "agent-1"),
        line="✅ Alice added <Helper>",
    )

    [update] = client.updated
    assert update["channel"] == "C1" and update["ts"] == "1.0"
    assert update["text"] == "No agents yet."
    section, actions, settled = update["blocks"]
    assert section["type"] == "section"
    assert [b["value"] for b in actions["elements"]] == ["agent-2"]
    assert settled == {
        "type": "context",
        "elements": [{"type": "mrkdwn", "text": "✅ Alice added &lt;Helper&gt;"}],
    }
    assert adapter._pressed_cards == {}


def test_the_last_button_settled_takes_its_row_with_it() -> None:
    adapter, client = _adapter()
    payload = _press_payload(f"{INVITE_ACTION}:agent-1", "agent-1")
    payload["message"]["blocks"][1]["elements"].pop()

    _press(adapter, payload, line="✅ Alice added Helper")

    kinds = [block["type"] for block in client.updated[0]["blocks"]]
    assert kinds == ["section", "context"]


def test_a_settle_slack_refuses_does_not_raise() -> None:
    adapter, client = _adapter()
    client.update_error = "message_not_found"

    _press(
        adapter,
        _press_payload(f"{INVITE_ACTION}:agent-1", "agent-1"),
        line="✅ Alice added Helper",
    )

    assert client.updated == []


def test_a_notice_longer_than_a_section_keeps_its_buttons() -> None:
    adapter, client = _adapter()

    _run(
        adapter.admin_invite_message(
            "C1", "word " * 900, None, message_type="no_agents", offers=OFFERS
        )
    )

    [posted] = client.posted
    kinds = [block["type"] for block in posted["blocks"]]
    assert kinds == ["section", "section", "actions"]

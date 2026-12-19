"""The Slack app's Home tab is published for whoever opens it, once per view
version, so nobody sees Slack's own placeholder."""

from __future__ import annotations

import json
from typing import Any

from slack_sdk.errors import SlackApiError

from switch_core.bridges.collaboration.own_app_setup import SLACK_BOT_EVENTS
from switch_core.bridges.collaboration.slack.adapter import (
    OFFICIAL_COMMAND_PREFIX,
    SlackAdapter,
    SlackConnectionConfig,
)
from switch_core.bridges.collaboration.slack.app_home import (
    HOME_VIEW_VERSION,
    home_view,
)


class _WebClient:
    def __init__(self, *, refuse: bool) -> None:
        self.published: list[dict[str, Any]] = []
        self._refuse = refuse

    async def views_publish(self, *, user_id: str, view: dict[str, Any]) -> None:
        if self._refuse:
            raise SlackApiError("refused", {"ok": False, "error": "invalid_blocks"})
        self.published.append({"user_id": user_id, "view": view})


def _adapter(
    *, refuse: bool, event_delivery: str = "socket_mode"
) -> tuple[SlackAdapter, _WebClient]:
    adapter = SlackAdapter(
        config=SlackConnectionConfig(
            bot_token="xoxb-test",
            app_token="" if event_delivery == "webhook" else "xapp-test",
            workspace_id="T123",
            event_delivery=event_delivery,
        )
    )
    adapter._bot_user_id = "UBOT"
    client = _WebClient(refuse=refuse)
    adapter._web_client = client  # type: ignore[assignment]
    return adapter, client


async def _open(adapter: SlackAdapter, event: dict[str, Any]) -> None:
    await adapter.dispatch_event(
        envelope_type="events_api",
        payload={"event": {"type": "app_home_opened", **event}},
    )


async def test_a_first_visit_gets_the_home_view() -> None:
    adapter, client = _adapter(refuse=False)

    await _open(adapter, {"user": "U1", "tab": "home"})

    assert client.published == [{"user_id": "U1", "view": home_view("UBOT", "")}]


async def test_official_app_home_view_prefixes_commands() -> None:
    adapter, client = _adapter(refuse=False, event_delivery="webhook")

    await _open(adapter, {"user": "U1", "tab": "home"})

    assert client.published == [
        {"user_id": "U1", "view": home_view("UBOT", OFFICIAL_COMMAND_PREFIX)}
    ]
    text = json.dumps(client.published[0]["view"])
    assert "`/switch-invite-agent @agent-name`" in text
    assert "`/switch-help`" in text
    assert "`/invite <@UBOT>`" in text


async def test_a_current_view_is_left_as_it_is() -> None:
    adapter, client = _adapter(refuse=False)

    await _open(
        adapter,
        {"user": "U1", "tab": "home", "view": {"private_metadata": HOME_VIEW_VERSION}},
    )

    assert client.published == []


async def test_an_older_view_is_replaced() -> None:
    adapter, client = _adapter(refuse=False)

    await _open(
        adapter,
        {"user": "U1", "tab": "home", "view": {"private_metadata": "switch-home:0"}},
    )

    assert [entry["user_id"] for entry in client.published] == ["U1"]


async def test_opening_the_messages_tab_publishes_nothing() -> None:
    adapter, client = _adapter(refuse=False)

    await _open(adapter, {"user": "U1", "tab": "messages"})

    assert client.published == []


async def test_a_refused_publish_is_logged_not_raised(caplog: Any) -> None:
    adapter, _ = _adapter(refuse=True)

    await _open(adapter, {"user": "U1", "tab": "home"})

    assert "invalid_blocks" in caplog.text


async def test_a_press_on_the_home_tab_is_not_an_interaction(caplog: Any) -> None:
    adapter, _ = _adapter(refuse=False)
    pressed: list[Any] = []

    async def on_interaction(event: Any) -> None:
        pressed.append(event)

    adapter.set_interaction_handler(on_interaction)

    await adapter.dispatch_event(
        envelope_type="interactive",
        payload={
            "type": "block_actions",
            "user": {"id": "U1"},
            "container": {"type": "view", "view_id": "V1"},
            "view": {"type": "home"},
            "actions": [{"action_id": "home_docs"}],
        },
    )

    assert pressed == []
    assert "missing user or channel" not in caplog.text


def test_the_app_subscribes_to_home_visits() -> None:
    assert "app_home_opened" in SLACK_BOT_EVENTS


def test_the_view_fits_slacks_limits() -> None:
    view = home_view("UBOT", OFFICIAL_COMMAND_PREFIX)
    blocks = view["blocks"]

    assert len(blocks) <= 100
    assert len(json.dumps(view)) <= 250_000
    assert len(view["private_metadata"]) <= 3000
    for block in blocks:
        if block["type"] == "header":
            assert len(block["text"]["text"]) <= 150
        if block["type"] == "section":
            assert len(block["text"]["text"]) <= 3000
        if block["type"] == "actions":
            for element in block["elements"]:
                assert len(element["text"]["text"]) <= 75
                assert element["url"].startswith("https://")

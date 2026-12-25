"""Shared UI-card lifecycle contract across Slack, Discord, Teams, Telegram, and Mattermost.

Every rich-card adapter supporting `settle_card_press` and `update_admin_card`
must satisfy the same contract:
1. `settle_card_press` removes all interactive action buttons, preserves link
   buttons, and appends the escaped `"✅ <who> pressed <label>"` attribution.
2. `update_admin_card(..., spec=None)` removes all buttons and updates the text.
3. `update_admin_card(..., spec=...)` redraws the new state's buttons and expiry.
4. A refused `update_admin_card` logs `"so it stays as it was"` at WARNING and
   does not raise.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pytest
from slack_sdk.socket_mode.request import SocketModeRequest

from switch_core.bridges.agent.agent_change_requests import again_card
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.teams.connector import BotConnectorRefused
from switch_core.ui_spec import UISpec, parse_ui_spec

from .test_discord_sdk_only import (
    CHANNEL_ID as DISCORD_CHANNEL_ID,
)
from .test_discord_sdk_only import (
    ROOT_MESSAGE_ID as DISCORD_ROOT_ID,
)
from .test_discord_sdk_only import (
    _guild_setup as _discord_guild_setup,
)
from .test_discord_ui_cards import (
    EXPIRES as DISCORD_EXPIRES,
)
from .test_discord_ui_cards import (
    EXPIRY_MARK as DISCORD_EXPIRY_MARK,
)
from .test_discord_ui_cards import (
    FULL as DISCORD_FULL,
)
from .test_discord_ui_cards import (
    NOTICE as DISCORD_NOTICE,
)
from .test_discord_ui_cards import (
    NOTICE_TEXT as DISCORD_NOTICE_TEXT,
)
from .test_discord_ui_cards import (
    TYPED as DISCORD_TYPED,
)
from .test_discord_ui_cards import (
    _agents_webhook as _discord_agents_webhook,
)
from .test_discord_ui_cards import (
    _buttons as _discord_buttons,
)
from .test_discord_ui_cards import (
    _CardMessage as _DiscordCardMessage,
)
from .test_discord_ui_cards import (
    _CardPress as _DiscordCardPress,
)
from .test_discord_ui_cards import (
    _handled as _discord_handled,
)
from .test_mattermost_press import CHANNEL as MM_CHANNEL
from .test_mattermost_press import USER as MM_USER
from .test_mattermost_press import _adapter as _mm_adapter
from .test_mattermost_press import _record as _mm_record
from .test_mattermost_sdk_only import _posts as _mm_posts
from .test_mattermost_ui_cards import FULL as MM_FULL
from .test_mattermost_ui_cards import ZERO_WIDTH_SPACE
from .test_mattermost_ui_cards import _send as _mm_send
from .test_slack_ui_cards import (
    EXPIRES as SLACK_EXPIRES,
)
from .test_slack_ui_cards import (
    EXPIRY_MARK as SLACK_EXPIRY_MARK,
)
from .test_slack_ui_cards import (
    FULL as SLACK_FULL,
)
from .test_slack_ui_cards import (
    NOTICE as SLACK_NOTICE,
)
from .test_slack_ui_cards import (
    _adapter as _slack_adapter,
)
from .test_slack_ui_cards import (
    _blocks as _slack_blocks,
)
from .test_slack_ui_cards import (
    _named as _slack_named,
)
from .test_slack_ui_cards import (
    _press_payload as _slack_press_payload,
)
from .test_slack_ui_cards import (
    _Socket as _SlackSocket,
)
from .test_teams_card_buttons import _handled as _teams_handled
from .test_teams_sdk_only import CHANNEL as TEAMS_CHANNEL
from .test_teams_ui_cards import (
    EXPIRES as TEAMS_EXPIRES,
)
from .test_teams_ui_cards import (
    NOTICE as TEAMS_NOTICE,
)
from .test_teams_ui_cards import (
    _card as _teams_card,
)
from .test_teams_ui_cards import (
    _notice as _teams_notice,
)
from .test_telegram_adapter import CHAT_ID as TG_CHAT_ID
from .test_telegram_adapter import _adapter as _tg_adapter
from .test_telegram_adapter import _bot as _tg_bot
from .test_telegram_ui_cards import (
    CHANNEL as TG_CHANNEL,
)
from .test_telegram_ui_cards import (
    _buttons as _tg_buttons,
)
from .test_telegram_ui_cards import (
    _el as _tg_el,
)
from .test_telegram_ui_cards import (
    _send as _tg_send,
)
from .test_telegram_ui_cards import (
    _spec as _tg_spec,
)

# ── Settle-card-press contract (all 5 platforms) ──────────────────────────────


@dataclass(frozen=True)
class SettledResult:
    action_button_count: int
    link_urls: list[str]
    chosen_text: str


@dataclass(frozen=True)
class SettleHarness:
    name: str
    run_settle: Callable[[], Awaitable[SettledResult]]
    expected_chosen: str


async def _slack_settle() -> SettledResult:
    adapter, client = _slack_adapter()
    more = {
        "type": "actions",
        "elements": [
            {"type": "button", "action_id": "switch.ui:again", "value": "again"}
        ],
    }
    blocks = [*_slack_blocks(SLACK_FULL), more]
    adapter._resolve_user_name = _slack_named("alice", "a<b>&c")  # type: ignore[method-assign]

    async def _on_press(interaction: InboundInteraction) -> None:
        await adapter.settle_card_press(
            interaction, "Go", author="my-agent", spec=SLACK_FULL, body="text"
        )

    adapter.set_interaction_handler(_on_press)
    await adapter._handle_socket_event(
        _SlackSocket(),  # type: ignore[arg-type]
        SocketModeRequest(
            type="interactive",
            envelope_id="e1",
            payload=_slack_press_payload(blocks),
        ),
    )
    assert adapter._pressed_cards == {}
    update = client.updated[0]
    action_count = 0
    link_urls: list[str] = []
    for block in update["blocks"]:
        if block.get("type") == "actions":
            for el in block.get("elements", []):
                if "url" in el:
                    link_urls.append(el["url"])
                else:
                    action_count += 1
    chosen = update["blocks"][-1]["elements"][0]["text"]
    return SettledResult(
        action_button_count=action_count,
        link_urls=link_urls,
        chosen_text=chosen,
    )


async def _discord_settle() -> SettledResult:
    adapter, channel, thread, _ = _discord_guild_setup()
    seen: list[InboundInteraction] = []

    async def _on_press(interaction: InboundInteraction) -> None:
        seen.append(interaction)
        await adapter.settle_card_press(
            interaction, "Stop", author="my-agent", spec=DISCORD_FULL, body="text"
        )

    adapter.set_interaction_handler(_on_press)
    await adapter.send_ui_message(
        str(DISCORD_CHANNEL_ID),
        "my-agent",
        DISCORD_FULL,
        "text",
        f"{DISCORD_CHANNEL_ID}:{DISCORD_ROOT_ID}",
        room_wide_mention=False,
    )
    sent = _discord_agents_webhook(channel).sent[0]
    press = _DiscordCardPress(
        "switch.ui:stop halt now",
        channel=thread,
        message=_DiscordCardMessage(thread, sent),
    )
    await adapter._handle_interaction(press)  # type: ignore[arg-type]
    assert adapter._pressed_cards == {}
    redraw = press.redraws[0]
    view = redraw["view"]
    action_count = 0
    link_urls: list[str] = []
    if view is not None:
        for item in view.children:
            if item.url:
                link_urls.append(item.url)
            else:
                action_count += 1
    footer = redraw["embeds"][-1].footer.text or ""
    return SettledResult(
        action_button_count=action_count,
        link_urls=link_urls,
        chosen_text=footer,
    )


async def _telegram_settle() -> SettledResult:
    spec: UISpec = _tg_spec(
        {
            "a1": _tg_el("Actions", ["go", "docs"]),
            "go": _tg_el("Button", id="go", label="Go"),
            "docs": _tg_el("LinkButton", label="Docs", url="https://example.com/docs"),
            "a2": _tg_el("Actions", ["no"]),
            "no": _tg_el("Button", id="no", label="No"),
        },
        ["a1", "a2"],
        title="Pick",
    )
    sender = _tg_adapter()
    ref = await _tg_send(sender, spec)
    assert ref is not None
    adapter = _tg_adapter()
    await adapter.settle_card_press(
        InboundInteraction(
            channel_id=TG_CHANNEL,
            sender_id="9",
            sender_name="alice",
            sender_display_name="a<b>&c",
            action_id="switch.ui:#1",
            value="",
            message_ref=ref,
        ),
        "Go",
        author="scout",
        spec=spec,
        body="fallback",
    )
    [edit] = _tg_bot(adapter).edits
    assert edit["chat_id"] == TG_CHAT_ID and edit["message_id"] == 501
    action_count = 0
    link_urls: list[str] = []
    for row in _tg_buttons(edit):
        for btn in row:
            if btn.url:
                link_urls.append(btn.url)
            else:
                action_count += 1
    return SettledResult(
        action_button_count=action_count,
        link_urls=link_urls,
        chosen_text=edit["text"].splitlines()[-1],
    )


async def _mattermost_settle() -> SettledResult:
    adapter = _mm_adapter()
    _mm_record(adapter)
    ref = await _mm_send(adapter)
    posts = _mm_posts(adapter)
    for att in posts.stored["post-1"]["props"]["attachments"]:
        for action in att.get("actions", []):
            action.pop("integration")
    await adapter.settle_card_press(
        InboundInteraction(
            channel_id=MM_CHANNEL,
            sender_id=MM_USER,
            sender_name="alice",
            sender_display_name="@alice",
            action_id="switch.ui:go",
            value="g",
            message_ref=ref,
        ),
        "Go",
        author="worker",
        spec=MM_FULL,
        body="the body",
    )
    patched_ref, patch = posts.patched[-1]
    assert patched_ref == ref
    assert patch["props"]["from_bot"] == "true"
    atts = patch["props"]["attachments"]
    action_count = sum(len(a.get("actions", [])) for a in atts)
    link_urls = (
        ["https://example.com/docs"]
        if any("[Docs](https://example.com/docs)" in a.get("text", "") for a in atts)
        else []
    )
    footers = [a.get("footer") for a in atts if a.get("footer")]
    assert len(footers) == 1
    return SettledResult(
        action_button_count=action_count,
        link_urls=link_urls,
        chosen_text=footers[0],
    )


SETTLE_HARNESSES = (
    SettleHarness("slack", _slack_settle, "✅ a&lt;b&gt;&amp;c pressed Go"),
    SettleHarness("discord", _discord_settle, "✅ Kim Lee pressed Stop"),
    SettleHarness("telegram", _telegram_settle, "✅ a&lt;b&gt;&amp;c pressed Go"),
    SettleHarness(
        "mattermost", _mattermost_settle, f"✅ @{ZERO_WIDTH_SPACE}alice pressed Go"
    ),
)


@pytest.mark.parametrize("h", SETTLE_HARNESSES, ids=lambda h: h.name)
async def test_settled_card_removes_actions_keeps_links_and_names_chooser(
    h: SettleHarness,
) -> None:
    res = await h.run_settle()
    assert res.action_button_count == 0
    assert res.link_urls == ["https://example.com/docs"]
    assert res.chosen_text == h.expected_chosen


# ── Admin-notice update contract (Slack, Discord, Teams) ──────────────────────


@dataclass(frozen=True)
class NoticeUpdateHarness:
    name: str
    update_ended: Callable[[], Awaitable[tuple[int, str]]]
    update_states: Callable[[], Awaitable[tuple[list[str], list[str], str]]]
    update_refused: Callable[[], Awaitable[int]] | None = None


async def _slack_notice_ended() -> tuple[int, str]:
    adapter, client = _slack_adapter()
    await adapter.update_admin_card(
        "C1", "C1:9.0", "asks\n\n✅ Approved by ada", None, None
    )
    [updated] = client.updated
    assert updated["ts"] == "9.0"
    actions = sum(1 for b in updated["blocks"] if b.get("type") == "actions")
    return actions, updated["text"]


async def _slack_notice_states() -> tuple[list[str], list[str], str]:
    adapter, client = _slack_adapter()
    await adapter.update_admin_card(
        "C1", "C1:9.0", "Expired", parse_ui_spec(again_card("n-1")), None
    )
    await adapter.update_admin_card(
        "C1", "C1:9.0", "Waiting", SLACK_NOTICE, SLACK_EXPIRES
    )
    expired, waiting = client.updated
    exp_labels = [e["text"]["text"] for e in expired["blocks"][1]["elements"]]
    wait_labels = [e["text"]["text"] for e in waiting["blocks"][-1]["elements"]]
    assert waiting["text"] == "Waiting" + SLACK_EXPIRY_MARK
    return exp_labels, wait_labels, waiting["text"]


async def _slack_notice_refused() -> int:
    adapter, client = _slack_adapter()
    client.update_error = "message_not_found"
    await adapter.update_admin_card("C1", "C1:9.0", "Expired", None, None)
    assert [(a["channel"], a["ts"]) for a in client.update_attempts] == [("C1", "9.0")]
    return len(client.updated)


async def _discord_notice_ended() -> tuple[int, str]:
    adapter, channel, _thread, _ = _discord_guild_setup()
    _discord_handled(adapter)
    ref = await adapter.admin_card(
        str(DISCORD_CHANNEL_ID),
        DISCORD_NOTICE_TEXT,
        DISCORD_NOTICE,
        None,
        fallback=DISCORD_TYPED,
        expires_at=DISCORD_EXPIRES,
    )
    assert ref is not None
    await adapter.update_admin_card(
        str(DISCORD_CHANNEL_ID), ref, "asks\n\n✅ Approved by ada", None, None
    )
    [edit] = channel.messages[501].edits
    assert edit["view"] is None
    return 0, edit["content"]


async def _discord_notice_states() -> tuple[list[str], list[str], str]:
    adapter, channel, _thread, _ = _discord_guild_setup()
    _discord_handled(adapter)
    ref = await adapter.admin_card(
        str(DISCORD_CHANNEL_ID),
        DISCORD_NOTICE_TEXT,
        DISCORD_NOTICE,
        None,
        fallback=DISCORD_TYPED,
        expires_at=DISCORD_EXPIRES,
    )
    assert ref is not None
    await adapter.update_admin_card(
        str(DISCORD_CHANNEL_ID), ref, "Expired", parse_ui_spec(again_card("n-1")), None
    )
    await adapter.update_admin_card(
        str(DISCORD_CHANNEL_ID), ref, "Waiting", DISCORD_NOTICE, DISCORD_EXPIRES
    )
    expired, waiting = channel.messages[501].edits
    exp_labels = [label for label, _id, _style in _discord_buttons(expired["view"])]
    wait_labels = [label for label, _id, _style in _discord_buttons(waiting["view"])]
    assert waiting["content"] == "Waiting" + DISCORD_EXPIRY_MARK
    return exp_labels, wait_labels, waiting["content"]


async def _teams_notice_ended() -> tuple[int, str]:
    adapter, connector, _ = _teams_handled()
    ref = await _teams_notice(adapter)
    assert ref is not None
    await adapter.update_admin_card(
        TEAMS_CHANNEL, ref, "asks\n\n✅ Approved by ada", None, None
    )
    [update] = connector.updates
    card = _teams_card(update["activity"])
    assert card["version"] == "1.4"
    actions = sum(1 for e in card["body"] if e.get("type") == "ActionSet")
    text = "\n\n".join(e["text"] for e in card["body"] if e.get("type") == "TextBlock")
    return actions, text


async def _teams_notice_states() -> tuple[list[str], list[str], str]:
    adapter, connector, _ = _teams_handled()
    ref = await _teams_notice(adapter)
    assert ref is not None
    await adapter.update_admin_card(
        TEAMS_CHANNEL, ref, "Expired", parse_ui_spec(again_card("n-1")), None
    )
    await adapter.update_admin_card(
        TEAMS_CHANNEL, ref, "Waiting", TEAMS_NOTICE, TEAMS_EXPIRES
    )
    expired, waiting = (_teams_card(u["activity"])["body"] for u in connector.updates)
    exp_labels = [a["title"] for a in expired[-1]["actions"]]
    wait_labels = [a["title"] for a in waiting[-1]["actions"]]
    return exp_labels, wait_labels, waiting[1]["text"]


async def _teams_notice_refused() -> int:
    adapter, connector, _ = _teams_handled()
    ref = await _teams_notice(adapter)
    assert ref is not None
    connector.fail_update = BotConnectorRefused("no", status=400, retry_after=None)
    await adapter.update_admin_card(TEAMS_CHANNEL, ref, "done", None, None)
    return len(connector.updates)


NOTICE_HARNESSES = (
    NoticeUpdateHarness(
        "slack", _slack_notice_ended, _slack_notice_states, _slack_notice_refused
    ),
    NoticeUpdateHarness("discord", _discord_notice_ended, _discord_notice_states, None),
    NoticeUpdateHarness(
        "teams", _teams_notice_ended, _teams_notice_states, _teams_notice_refused
    ),
)


@pytest.mark.parametrize("h", NOTICE_HARNESSES, ids=lambda h: h.name)
async def test_updating_notice_to_ended_removes_buttons(
    h: NoticeUpdateHarness,
) -> None:
    actions, text = await h.update_ended()
    assert actions == 0
    assert "Approved by ada" in text


@pytest.mark.parametrize("h", NOTICE_HARNESSES, ids=lambda h: h.name)
async def test_updating_notice_redraws_new_state_buttons_and_expiry(
    h: NoticeUpdateHarness,
) -> None:
    exp_labels, wait_labels, expiry_text = await h.update_states()
    assert exp_labels == ["Ask again"]
    assert wait_labels == ["Approve", "Drop"]
    assert expiry_text


@pytest.mark.parametrize(
    "h",
    [h for h in NOTICE_HARNESSES if h.update_refused is not None],
    ids=lambda h: h.name,
)
async def test_refused_notice_update_logs_warning_and_does_not_raise(
    h: NoticeUpdateHarness, caplog: pytest.LogCaptureFixture
) -> None:
    assert h.update_refused is not None
    with caplog.at_level(logging.WARNING):
        updated_count = await h.update_refused()
    assert updated_count == 0
    assert "so it stays as it was" in caplog.text

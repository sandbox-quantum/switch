"""Invite buttons under Switch's own notices on Discord: drawn on the bot's
own message, pressed, and greyed out once the agent is in."""

from __future__ import annotations

import logging
from typing import Any

import discord
import pytest

from switch_core.bridges.collaboration.discord.adapter import (
    _INVITE_LINE_MAX,
    _SUBTEXT,
    DiscordAdapter,
)
from switch_core.bridges.collaboration.discord.chunking import MAX_MESSAGE
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.invite_offers import INVITE_ACTION, InviteOffer

from .test_discord_card_buttons import (
    PRESSER_DISPLAY_NAME,
    PRESSER_ID,
    PRESSER_NAME,
    _Interaction,
)
from .test_discord_sdk_only import (
    CHANNEL_ID,
    ROOT_MESSAGE_ID,
    _adapter,
    _Channel,
    _guild_setup,
    _http_error,
)

HELPER_ID = "00000000-0000-4000-8000-000000000001"
REVIEWER_ID = "00000000-0000-4000-8000-000000000002"
OFFERS = [
    InviteOffer(agent_id=HELPER_ID, agent_label="Helper", message_id=None),
    InviteOffer(agent_id=REVIEWER_ID, agent_label="Reviewer", message_id=None),
]
ROOT = f"{CHANNEL_ID}:{ROOT_MESSAGE_ID}"


def _handled(adapter: DiscordAdapter) -> list[InboundInteraction]:
    seen: list[InboundInteraction] = []

    async def took(interaction: InboundInteraction) -> None:
        seen.append(interaction)

    adapter.set_interaction_handler(took)
    return seen


def _buttons(view: Any) -> list[tuple[str | None, str | None, bool]]:
    return [
        (item.label, item.custom_id, item.disabled)
        for item in view.children
        if isinstance(item, discord.ui.Button)
    ]


def _no_webhook_posts(channel: _Channel) -> bool:
    return all(not webhook.sent for webhook in channel.existing_webhooks)


# ── Posting ──────────────────────────────────────────────────────────────────


async def test_the_notice_is_posted_as_the_bot_with_a_button_per_agent() -> None:
    adapter, channel, thread, _ = _guild_setup()
    _handled(adapter)

    ref = await adapter.admin_invite_message(
        str(CHANNEL_ID),
        "**Helper** isn't in this room.",
        ROOT,
        message_type="absent_agent",
        offers=OFFERS,
    )

    # In the thread it was asked in, as the bot itself rather than a webhook.
    [sent] = thread.sent
    assert channel.sent == [] and _no_webhook_posts(channel)
    assert ref == f"{ROOT_MESSAGE_ID}:501"
    assert sent["content"] == "**Helper** isn't in this room."
    assert sent["suppress_embeds"] is True
    assert sent["allowed_mentions"].everyone is False
    assert _buttons(sent["view"]) == [
        ("Invite Helper", f"{INVITE_ACTION}:{HELPER_ID}", False),
        ("Invite Reviewer", f"{INVITE_ACTION}:{REVIEWER_ID}", False),
    ]
    assert sent["view"].is_finished()


async def test_the_notice_reads_exactly_as_admin_message_would_post_it() -> None:
    content = "**Helper** isn't here. Run `!invite-agent @Helper` to add it."
    plain, plain_channel, _thread, _ = _guild_setup()
    invited, invited_channel, _thread, _ = _guild_setup()
    _handled(invited)
    for adapter in (plain, invited):
        # A server where a typed `!command` never arrives names the slash form.
        adapter._hears_only_mentions = lambda: True  # type: ignore[method-assign]

    await plain.admin_message(str(CHANNEL_ID), content, None, message_type="x")
    await invited.admin_invite_message(
        str(CHANNEL_ID), content, None, message_type="x", offers=OFFERS
    )

    assert invited_channel.sent[0]["content"] == plain_channel.sent[0]["content"]
    assert "`!" not in invited_channel.sent[0]["content"]


async def test_without_anywhere_for_a_press_to_go_the_notice_is_posted_alone() -> None:
    adapter, channel, _thread, _ = _guild_setup()

    ref = await adapter.admin_invite_message(
        str(CHANNEL_ID), "No agents yet.", None, message_type="no_agents", offers=OFFERS
    )

    [sent] = channel.sent
    assert "view" not in sent
    assert sent["content"] == "No agents yet."
    assert ref == f"{CHANNEL_ID}:501"


class _RefusesButtons(_Channel):
    """A channel whose send fails with `error` whenever it carries buttons."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error
        self.tried: list[dict[str, Any]] = []

    async def send(self, content: str, **kwargs: Any) -> Any:
        if "view" in kwargs:
            self.tried.append({"content": content, **kwargs})
            raise self.error
        return await super().send(content, **kwargs)


def _refusing(error: Exception) -> tuple[DiscordAdapter, _RefusesButtons]:
    channel = _RefusesButtons(error)
    adapter = _adapter({CHANNEL_ID: channel})
    _handled(adapter)
    return adapter, channel


async def test_a_notice_discord_refuses_with_buttons_is_posted_alone() -> None:
    adapter, channel = _refusing(_http_error(400))

    ref = await adapter.admin_invite_message(
        str(CHANNEL_ID), "No agents yet.", None, message_type="no_agents", offers=OFFERS
    )

    assert len(channel.tried) == 1
    [sent] = channel.sent
    assert "view" not in sent
    assert sent["content"] == "No agents yet."
    assert ref == f"{CHANNEL_ID}:501"


async def test_a_failure_that_may_have_posted_is_not_posted_again() -> None:
    adapter, channel = _refusing(_http_error(500))

    ref = await adapter.admin_invite_message(
        str(CHANNEL_ID), "No agents yet.", None, message_type="no_agents", offers=OFFERS
    )

    assert ref is None
    assert channel.sent == []


async def test_a_notice_keeps_room_for_a_settled_line_per_button() -> None:
    room = len(OFFERS) * (1 + len(_SUBTEXT) + _INVITE_LINE_MAX)
    adapter, channel, _thread, _ = _guild_setup()
    _handled(adapter)

    await adapter.admin_invite_message(
        str(CHANNEL_ID),
        "x" * (MAX_MESSAGE - room),
        None,
        message_type="x",
        offers=OFFERS,
    )
    await adapter.admin_invite_message(
        str(CHANNEL_ID),
        "x" * (MAX_MESSAGE - room + 1),
        None,
        message_type="x",
        offers=OFFERS,
    )

    fits, too_long = channel.sent
    assert "view" in fits
    assert "view" not in too_long
    assert len(too_long["content"]) == MAX_MESSAGE - room + 1


async def test_a_notice_longer_than_one_message_is_split_without_buttons() -> None:
    adapter, channel, _thread, _ = _guild_setup()
    _handled(adapter)

    ref = await adapter.admin_invite_message(
        str(CHANNEL_ID),
        "word " * 600,
        None,
        message_type="x",
        offers=OFFERS,
    )

    assert len(channel.sent) == 2
    assert all("view" not in sent for sent in channel.sent)
    assert ref == f"{CHANNEL_ID}:501"


# ── Pressing ─────────────────────────────────────────────────────────────────


class _InvitePress(_Interaction):
    def __init__(self, custom_id: str, *, channel: Any, message: Any) -> None:
        super().__init__(custom_id, channel=channel, message=message)
        self.redraws: list[dict[str, Any]] = []
        self.edit_error: Exception | None = None

    async def edit_original_response(self, **kwargs: Any) -> None:
        if self.edit_error is not None:
            raise self.edit_error
        self.redraws.append(kwargs)


class _Notice:
    """The notice as a press hands it back: its content and its buttons."""

    def __init__(self, channel: Any, sent: dict[str, Any]) -> None:
        self.id = 501
        self.channel = channel
        self.content = sent["content"]
        self.embeds: list[discord.Embed] = []
        self.components = [
            discord.ActionRow(row)  # type: ignore[arg-type]
            for row in sent["view"].to_components()
        ]


async def _press(
    agent_id: str, line: str | None, *, edit_error: Exception | None = None
) -> tuple[DiscordAdapter, _InvitePress, list[InboundInteraction], str | None]:
    """Post the notice in a thread, press the Invite for `agent_id` on it and,
    given a `line`, settle the press the way the bridge does."""
    adapter, _channel, thread, _ = _guild_setup()
    seen: list[InboundInteraction] = []

    async def took(interaction: InboundInteraction) -> None:
        seen.append(interaction)
        if line is not None:
            await adapter.settle_invite_press(interaction, line)

    adapter.set_interaction_handler(took)
    ref = await adapter.admin_invite_message(
        str(CHANNEL_ID),
        "**Helper** isn't in this room.",
        ROOT,
        message_type="absent_agent",
        offers=OFFERS,
    )
    press = _InvitePress(
        f"{INVITE_ACTION}:{agent_id}",
        channel=thread,
        message=_Notice(thread, thread.sent[0]),
    )
    press.edit_error = edit_error
    await adapter._handle_interaction(press)  # type: ignore[arg-type]
    return adapter, press, seen, ref


async def test_a_press_reads_back_as_the_invite_action_naming_the_agent() -> None:
    adapter, press, seen, ref = await _press(REVIEWER_ID, line=None)

    [interaction] = seen
    assert press.response.deferred == 1
    assert interaction.action_id == INVITE_ACTION
    assert interaction.value == REVIEWER_ID
    # The ref the notice was posted under, which the bridge maps its row to.
    assert interaction.message_ref == ref
    # A notice in a thread belongs to the parent channel's room.
    assert interaction.channel_id == str(CHANNEL_ID)
    assert interaction.sender_id == str(PRESSER_ID)
    assert interaction.sender_name == PRESSER_NAME
    assert interaction.sender_display_name == PRESSER_DISPLAY_NAME
    assert press.redraws == []
    assert adapter._pressed_cards == {}


async def test_a_settled_press_greys_out_only_its_own_button() -> None:
    adapter, press, _seen, _ref = await _press(
        HELPER_ID, line="✅ Kim Lee added <Helper>"
    )

    [redraw] = press.redraws
    assert _buttons(redraw["view"]) == [
        ("Invite Helper", f"{INVITE_ACTION}:{HELPER_ID}", True),
        ("Invite Reviewer", f"{INVITE_ACTION}:{REVIEWER_ID}", False),
    ]
    assert redraw["view"].is_finished()
    # Under the notice, in grey, with the `<` defused.
    assert redraw["content"] == (
        "**Helper** isn't in this room.\n-# ✅ Kim Lee added <\u200bHelper>"
    )
    assert redraw["allowed_mentions"].everyone is False
    assert redraw["allowed_mentions"].users is False
    assert adapter._pressed_cards == {}


async def test_a_long_settled_line_is_cut_to_the_room_kept_for_it() -> None:
    _, press, _seen, _ref = await _press(HELPER_ID, line="✅ " + "a" * 500)

    added = press.redraws[0]["content"].split(f"\n{_SUBTEXT}", 1)[1]
    assert len(added) == _INVITE_LINE_MAX
    assert added.endswith("…")


async def test_a_settle_discord_refuses_does_not_raise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        _, press, seen, _ref = await _press(
            HELPER_ID, line="✅ Kim Lee added Helper", edit_error=_http_error(400)
        )

    assert len(seen) == 1
    assert press.redraws == []
    assert "stays pressable" in caplog.text


async def test_settling_with_no_press_held_leaves_the_notice_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter, _channel, thread, _ = _guild_setup()

    with caplog.at_level(logging.WARNING):
        await adapter.settle_invite_press(
            InboundInteraction(
                channel_id=str(CHANNEL_ID),
                sender_id=str(PRESSER_ID),
                sender_name=PRESSER_NAME,
                sender_display_name=PRESSER_DISPLAY_NAME,
                action_id=INVITE_ACTION,
                value=HELPER_ID,
                message_ref=f"{thread.id}:501",
            ),
            "✅ Kim Lee added Helper",
        )

    assert "stays pressable" in caplog.text

"""Shared direct link-prompt lifecycle contract across Discord, Slack, Teams,
and Telegram.

Each adapter delivers a direct link prompt with ordered choice buttons ending
in "Not me", routes a button press back as an `InboundInteraction` carrying the
prompt token, position, sender, and message reference, replaces the prompt text
without buttons when settled, and never raises when settling fails.
Platform-specific DM-unavailability errors, deep-link URLs, unfurl/preview
suppression, and wire payload shapes remain in each adapter's own
`test_*_link_prompts.py`.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import discord
import pytest
from telegram.error import BadRequest, Forbidden

from switch_core.bridges.collaboration.link_prompts import NOT_ME_LABEL
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.session.renderers import (
    parse_answer_position,
    position_action,
)

from . import (
    test_discord_link_prompts as discord_lp,
)
from . import (
    test_slack_link_prompts as slack_lp,
)
from . import (
    test_teams_link_prompts as teams_lp,
)
from . import (
    test_telegram_link_prompts as telegram_lp,
)
from .test_discord_card_buttons import PRESSER_ID as DISCORD_PRESSER_ID
from .test_telegram_adapter import (
    _bot as _telegram_bot,
)
from .test_telegram_adapter import (
    _FakeCallbackQuery,
    _FakeChat,
    _FakeSentMessage,
    _FakeUpdate,
    _FakeUser,
)


@dataclass
class LinkPromptHarness:
    platform: str
    send_prompt: Callable[[], Awaitable[tuple[str, str, list[str]]]]
    press_button_two: Callable[[str, str], Awaitable[list[InboundInteraction]]]
    expected_sender_id: str
    settle_prompt: Callable[[str, str], Awaitable[tuple[str, int]]]
    settle_with_error: Callable[[str, str], Awaitable[None]]
    expected_warning: str | None


def _discord_harness() -> LinkPromptHarness:
    adapter, client = discord_lp._adapter()
    seen = discord_lp._handled(adapter)

    async def send_prompt() -> tuple[str, str, list[str]]:
        prompt = discord_lp._prompt()
        ref = await adapter.send_direct_prompt(str(discord_lp.ACCOUNT_ID), prompt)
        labels = [str(b.label) for b in discord_lp._buttons(client)]
        return ref, prompt.token, labels

    async def press_button_two(_ref: str, _token: str) -> list[InboundInteraction]:
        pressed = discord_lp._buttons(client)[1]
        press = discord_lp._Interaction(
            pressed.custom_id,
            channel=client.dm,
            message=discord_lp._Sent(client.dm, discord_lp.PROMPT_MESSAGE_ID),
            guild_id=None,
        )
        await adapter._handle_interaction(press)
        assert press.response.deferred == 1
        return list(seen)

    async def settle_prompt(ref: str, text: str) -> tuple[str, int]:
        await adapter.settle_direct_prompt(ref, text)
        edit = client.edits[-1]
        assert edit["channel_id"] == discord_lp.DM_CHANNEL_ID
        assert edit["message_id"] == discord_lp.PROMPT_MESSAGE_ID
        assert client.partial_types == [discord.ChannelType.private]
        return str(edit["content"]), 0 if edit["view"] is None else 1

    async def settle_with_error(ref: str, text: str) -> None:
        client.edit_error = discord_lp._forbidden()
        await adapter.settle_direct_prompt(ref, text)
        await adapter.settle_direct_prompt("not-a-ref", text)

    return LinkPromptHarness(
        platform="discord",
        send_prompt=send_prompt,
        press_button_two=press_button_two,
        expected_sender_id=str(DISCORD_PRESSER_ID),
        settle_prompt=settle_prompt,
        settle_with_error=settle_with_error,
        expected_warning="Could not replace Discord prompt",
    )


def _slack_harness() -> LinkPromptHarness:
    adapter = slack_lp._adapter()
    web = slack_lp._WebClient()
    adapter._web_client = web  # type: ignore[assignment]
    seen: list[InboundInteraction] = []

    async def on_interaction(interaction: InboundInteraction) -> None:
        seen.append(interaction)

    adapter.set_interaction_handler(on_interaction)

    async def send_prompt() -> tuple[str, str, list[str]]:
        prompt = slack_lp._PROMPT
        ref = await adapter.send_direct_prompt("U-ada", prompt)
        posted = dict(web.calls)["chat_postMessage"]
        _section, actions = posted["blocks"]
        labels = [str(b["text"]["text"]) for b in actions["elements"]]
        return ref, prompt.token, labels

    async def press_button_two(_ref: str, token: str) -> list[InboundInteraction]:
        await adapter.dispatch_event(
            envelope_type="interactive",
            payload=slack_lp._press(value=token, position=2),
        )
        return list(seen)

    async def settle_prompt(ref: str, text: str) -> tuple[str, int]:
        web.calls.clear()
        await adapter.settle_direct_prompt(ref, text)
        [(name, kwargs)] = web.calls
        assert name == "chat_update"
        assert kwargs["channel"] == "D42"
        assert kwargs["ts"] == "111.1"
        button_blocks = [b for b in kwargs["blocks"] if b["type"] == "actions"]
        return str(kwargs["text"]), len(button_blocks)

    async def settle_with_error(ref: str, text: str) -> None:
        adapter._web_client = slack_lp._WebClient(refuse="message_not_found")  # type: ignore[assignment]
        await adapter.settle_direct_prompt(ref, text)

    return LinkPromptHarness(
        platform="slack",
        send_prompt=send_prompt,
        press_button_two=press_button_two,
        expected_sender_id="U-ada",
        settle_prompt=settle_prompt,
        settle_with_error=settle_with_error,
        expected_warning=None,
    )


def _teams_harness() -> LinkPromptHarness:
    adapter, connector, seen = teams_lp._adapter()

    async def send_prompt() -> tuple[str, str, list[str]]:
        prompt = teams_lp._prompt()
        ref = await adapter.send_direct_prompt(teams_lp.PERSON, prompt)
        labels = [
            str(b["title"]) for b in teams_lp._buttons(connector.sends[0]["activity"])
        ]
        return ref, prompt.token, labels

    async def press_button_two(_ref: str, _token: str) -> list[InboundInteraction]:
        button = teams_lp._buttons(connector.sends[0]["activity"])[1]
        answer = await adapter._dispatch_activity(teams_lp._press(button))
        assert answer is not None and answer["statusCode"] == 200
        return list(seen)

    async def settle_prompt(ref: str, text: str) -> tuple[str, int]:
        await adapter.settle_direct_prompt(ref, text)
        update = connector.updates[-1]
        assert (update["service_url"], update["conversation_id"]) == (
            teams_lp.SERVICE_URL,
            teams_lp.CHAT,
        )
        assert update["activity_id"] == teams_lp.PROMPT_ID
        return teams_lp._text(update["activity"]), len(
            teams_lp._buttons(update["activity"])
        )

    async def settle_with_error(ref: str, text: str) -> None:
        err_adapter, _, _ = teams_lp._adapter(
            update_error=teams_lp.BotConnectorRefused(
                "403", status=403, retry_after=None
            )
        )
        await err_adapter.settle_direct_prompt(ref, text)

    return LinkPromptHarness(
        platform="teams",
        send_prompt=send_prompt,
        press_button_two=press_button_two,
        expected_sender_id=teams_lp.PERSON,
        settle_prompt=settle_prompt,
        settle_with_error=settle_with_error,
        expected_warning="Could not replace Teams prompt",
    )


def _telegram_harness() -> LinkPromptHarness:
    adapter = telegram_lp._adapter()
    seen: list[InboundInteraction] = []

    async def on_interaction(interaction: InboundInteraction) -> None:
        seen.append(interaction)

    adapter.set_interaction_handler(on_interaction)

    async def send_prompt() -> tuple[str, str, list[str]]:
        prompt = telegram_lp._prompt()
        ref = await adapter.send_direct_prompt(telegram_lp.PERSON, prompt)
        rows = telegram_lp._rows(_telegram_bot(adapter).messages[0]["reply_markup"])
        labels = [str(b["text"]) for row in rows for b in row]
        return ref, prompt.token, labels

    async def press_button_two(ref: str, token: str) -> list[InboundInteraction]:
        _chat_id, message_id = ref.split(":")
        private = _FakeChat(telegram_lp.PERSON_ID, chat_type="private", title=None)
        await adapter._handle_update(
            _FakeUpdate(
                callback_query=_FakeCallbackQuery(
                    data=f"sw:{token}:2",
                    message=_FakeSentMessage(private, int(message_id)),
                    from_user=_FakeUser(telegram_lp.PERSON_ID, username="ada"),
                )
            )
        )
        return list(seen)

    async def settle_prompt(ref: str, text: str) -> tuple[str, int]:
        await adapter.settle_direct_prompt(ref, text)
        edit = _telegram_bot(adapter).edits[-1]
        assert edit["chat_id"] == telegram_lp.PERSON_ID
        assert edit["parse_mode"] == "HTML"
        return str(edit["text"]), 0 if edit["reply_markup"] is None else 1

    async def settle_with_error(ref: str, text: str) -> None:
        for failure in (
            BadRequest("Message to edit not found"),
            Forbidden("Forbidden: bot was blocked by the user"),
            RuntimeError("the connection went away"),
        ):
            _telegram_bot(adapter).edit_error = failure
            await adapter.settle_direct_prompt(ref, text)

    return LinkPromptHarness(
        platform="telegram",
        send_prompt=send_prompt,
        press_button_two=press_button_two,
        expected_sender_id=telegram_lp.PERSON,
        settle_prompt=settle_prompt,
        settle_with_error=settle_with_error,
        expected_warning="Could not replace Telegram prompt",
    )


_FACTORIES: dict[str, Callable[[], LinkPromptHarness]] = {
    "discord": _discord_harness,
    "slack": _slack_harness,
    "teams": _teams_harness,
    "telegram": _telegram_harness,
}
_ALL_PLATFORMS = pytest.mark.parametrize(
    "platform", ["discord", "slack", "teams", "telegram"]
)


@_ALL_PLATFORMS
async def test_prompt_delivers_ordered_buttons_with_not_me_last(platform: str) -> None:
    harness = _FACTORIES[platform]()

    ref, _token, labels = await harness.send_prompt()

    assert ref
    assert len(labels) == 4
    assert labels[-1] == NOT_ME_LABEL


@_ALL_PLATFORMS
async def test_pressing_a_prompt_button_routes_back_with_token_position_and_ref(
    platform: str,
) -> None:
    harness = _FACTORIES[platform]()
    ref, token, _labels = await harness.send_prompt()

    seen = await harness.press_button_two(ref, token)

    assert len(seen) == 1
    interaction = seen[0]
    assert interaction.value == token
    assert interaction.action_id == position_action(2)
    assert parse_answer_position(interaction.action_id) == 2
    assert interaction.message_ref == ref
    assert interaction.sender_id == harness.expected_sender_id


@_ALL_PLATFORMS
async def test_settling_a_prompt_replaces_text_and_strips_buttons(
    platform: str,
) -> None:
    harness = _FACTORIES[platform]()
    ref, _token, _labels = await harness.send_prompt()

    settled_text, remaining_buttons = await harness.settle_prompt(
        ref, "✅ Linked to **Ada**."
    )

    assert "Linked" in settled_text
    assert "Ada" in settled_text
    assert remaining_buttons == 0


@_ALL_PLATFORMS
async def test_settling_a_prompt_that_cannot_be_replaced_never_raises(
    platform: str, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _FACTORIES[platform]()
    ref, _token, _labels = await harness.send_prompt()

    with caplog.at_level(logging.WARNING):
        await harness.settle_with_error(ref, "Cancelled.")

    if harness.expected_warning is not None:
        assert harness.expected_warning in caplog.text
        assert "Cancelled." in caplog.text

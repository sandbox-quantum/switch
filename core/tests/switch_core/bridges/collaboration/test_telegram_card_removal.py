"""Telegram-specific `remove_publication` edge cases (shared contract in `test_card_removal_contract.py`)."""

from __future__ import annotations

import pytest
from telegram.error import Forbidden, RetryAfter

from switch_core.bridges.collaboration.adapter import (
    RemovalFailed,
    RichContentThrottled,
)

from .test_telegram_adapter import CHAT_ID, _adapter, _bot

CARD_ID = 777
CARD = f"{CHAT_ID}:{CARD_ID}"
CHANNEL = str(CHAT_ID)


async def test_a_bot_thrown_out_of_the_chat_is_a_failure_too() -> None:
    """A definite refusal that is not about the message. Nothing was deleted,
    so nothing may be recorded."""
    adapter = _adapter()
    _bot(adapter).delete_error = Forbidden("bot was kicked")

    with pytest.raises(RemovalFailed):
        await adapter.remove_publication(CHANNEL, CARD)


async def test_a_rate_limit_is_charged_to_the_bot_and_remembered() -> None:
    """Telegram limits the bot, not the message, so a throttled deletion is
    the whole bridge being asked for quiet. Recording it is what stops the
    next publication in any chat discovering the same thing for itself."""
    adapter = _adapter()
    _bot(adapter).delete_error = RetryAfter(31)

    with pytest.raises(RichContentThrottled):
        await adapter.remove_publication(CHANNEL, CARD)

    assert adapter._rich_update_cooldown.remaining() > 25


async def test_a_wait_already_running_is_not_walked_into_again() -> None:
    """A deletion sent inside a 429 is a second refusal and a longer wait. It
    is not sent, and the caller is told how long is left rather than that the
    card could not be removed."""
    adapter = _adapter()
    adapter._rich_update_cooldown.start(20)

    with pytest.raises(RichContentThrottled) as raised:
        await adapter.remove_publication(CHANNEL, CARD)

    assert raised.value.retry_after > 0
    assert _bot(adapter).deletes == []

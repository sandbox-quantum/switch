"""Taking a Discord card back, and being able to say whether it worked.

Answering a request no longer removes its card: it is edited down to one line
saying what became of it and who decided, which keeps the channel a record of
what was asked and tells the person who pressed that the press landed. So
`removes_answered_cards` is off and nothing in the publication loop reaches the
seam below. It is kept, and kept honest here, because the flag is the whole of
the decision and the seam is what a reversal would need.

A card is posted by the publication webhook, and a webhook may delete what it
sent — so no Manage Messages permission is needed, which matters because the
documented install does not grant one. In a DM there is no webhook and the card
is the bot's own message, which it may always delete.

The other half is that a caller acting on the result — writing down that a card
is gone — must not be told success where none was established. That is why this
is not `delete_message`, which logs and returns either way.
"""

from __future__ import annotations

import logging
from typing import Any

import discord
import pytest

from switch_core.bridges.collaboration.adapter import (
    RemovalFailed,
    RichContentThrottled,
)
from switch_core.bridges.collaboration.discord.adapter import (
    _PUBLICATION_WEBHOOK_NAME,
    _WEBHOOK_NAME,
    DiscordAdapter,
)

from .test_discord_sdk_only import (
    CHANNEL_ID,
    DM_CHANNEL_ID,
    ROOT_MESSAGE_ID,
    _adapter,
    _DMChannel,
    _guild_setup,
    _http_error,
    _Message,
    _Response,
    _Webhook,
)

CARD_ID = 9999
CARD = f"{CHANNEL_ID}:{CARD_ID}"
THREADED_CARD = f"{ROOT_MESSAGE_ID}:{CARD_ID}"


def _unknown_message() -> discord.NotFound:
    """The 404 that is about the message — the only one that can mean absence."""
    return discord.NotFound(  # type: ignore[arg-type]
        _Response(), {"code": 10008, "message": "Unknown Message"}
    )


def _unknown_webhook() -> discord.NotFound:
    """The 404 that is about the webhook, and carries the same HTTP status."""
    return discord.NotFound(  # type: ignore[arg-type]
        _Response(), {"code": 10015, "message": "Unknown Webhook"}
    )


def _dm_setup() -> tuple[DiscordAdapter, _DMChannel]:
    channel = _DMChannel()
    return _adapter({DM_CHANNEL_ID: channel}), channel


async def test_a_card_in_a_thread_names_the_thread_it_is_in() -> None:
    """A webhook belongs to the parent channel, so the thread has to be passed
    alongside the id. Without it Discord looks at the channel root and reports
    a message that is plainly there as missing."""
    adapter, _channel, _thread, publication = _guild_setup()

    await adapter.remove_publication(str(CHANNEL_ID), THREADED_CARD)

    assert len(publication.deletes) == 1
    assert publication.deletes[0]["message_id"] == CARD_ID
    assert publication.deletes[0]["thread"].id == ROOT_MESSAGE_ID


async def test_a_card_in_a_dm_is_deleted_as_the_bot_s_own_message() -> None:
    """A DM has no webhooks at all — asking for one raises — so the card was
    posted by the bot and comes back the same way."""
    adapter, channel = _dm_setup()

    await adapter.remove_publication(str(DM_CHANNEL_ID), f"{DM_CHANNEL_ID}:{CARD_ID}")

    assert channel.deleted_ids == [CARD_ID]


async def test_a_dm_card_already_gone_is_treated_the_same_way(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The DM path deletes through a different call, so it needs its own
    evidence that a missing message is not an error."""
    adapter, channel = _dm_setup()
    channel.delete_error = _unknown_message()

    with caplog.at_level(logging.WARNING):
        await adapter.remove_publication(
            str(DM_CHANNEL_ID), f"{DM_CHANNEL_ID}:{CARD_ID}"
        )

    assert "already gone" in caplog.text


async def test_a_webhook_that_is_not_there_is_not_a_card_that_is_gone() -> None:
    """Discord answers "Unknown Webhook" with the same 404 as "Unknown
    Message". Reading the first as the second retires a card that is still on
    the screen, and nothing later looks at the row again."""
    adapter, _channel, _thread, publication = _guild_setup()
    publication.delete_error = _unknown_webhook()

    with pytest.raises(RemovalFailed) as raised:
        await adapter.remove_publication(str(CHANNEL_ID), CARD)

    assert isinstance(raised.value.__cause__, discord.NotFound)


async def test_failing_to_find_the_webhook_is_owed_and_deletes_nothing() -> None:
    """Resolving the webhook is a step before the deletion. Whatever it
    answers is about the webhook, and the card was never asked about."""
    adapter, channel, _thread, publication = _guild_setup()
    channel.webhook_error = _unknown_webhook()

    with pytest.raises(RemovalFailed):
        await adapter.remove_publication(str(CHANNEL_ID), CARD)

    assert publication.deletes == []


async def test_a_card_the_webhook_did_not_send_is_still_in_the_channel() -> None:
    """The publication webhook is looked up by name and created when none is
    found, so one deleted in the channel's settings is replaced by a webhook
    that sent none of the cards already posted. It answers "Unknown Message"
    for every one of them while they sit there, so the channel is asked."""
    adapter, channel, _thread, publication = _guild_setup()
    publication.delete_error = _unknown_message()
    channel.messages[CARD_ID] = _Message(channel, CARD_ID)

    with pytest.raises(RemovalFailed) as raised:
        await adapter.remove_publication(str(CHANNEL_ID), CARD)

    assert "still in the channel" in str(raised.value)


async def test_a_card_that_cannot_be_read_back_is_owed_rather_than_gone() -> None:
    """The confirming read is the whole of the evidence. Without it there is
    nothing to record, so a read that fails leaves the removal owed."""
    adapter, channel, _thread, publication = _guild_setup()
    publication.delete_error = _unknown_message()
    channel.fetch_error = _http_error(503)

    with pytest.raises(RemovalFailed):
        await adapter.remove_publication(str(CHANNEL_ID), CARD)


async def test_a_throttled_read_back_is_a_wait_like_any_other() -> None:
    """The likeliest 429 on the whole path, because this route is only reached
    after the webhook route has already answered — and the one where losing the
    delay costs most, since the caller then backs off against a number Discord
    had already named."""
    adapter, channel, _thread, publication = _guild_setup()
    publication.delete_error = _unknown_message()
    channel.fetch_error = _http_error(429, headers={"Retry-After": "17"})

    with pytest.raises(RichContentThrottled) as raised:
        await adapter.remove_publication(str(CHANNEL_ID), CARD)

    assert raised.value.retry_after == 17


async def test_a_rate_limit_the_library_raised_itself_also_waits() -> None:
    """discord.py reports a 429 two ways, and the one it raises before sending
    carries the delay as an attribute rather than a header."""
    adapter, _channel, _thread, publication = _guild_setup()
    publication.delete_error = discord.RateLimited(12.0)

    with pytest.raises(RichContentThrottled) as raised:
        await adapter.remove_publication(str(CHANNEL_ID), CARD)

    assert raised.value.retry_after == 12.0


async def test_a_channel_that_cannot_be_resolved_is_not_a_card_that_is_gone() -> None:
    """Deciding where to send the deletion comes first, and failing there says
    nothing about the card. Reading it as success would retire a card still on
    the screen."""
    adapter, _channel, _thread, _publication = _guild_setup()
    adapter._connection._client.fetch_errors[CHANNEL_ID] = _unknown_message()  # type: ignore[union-attr]
    adapter._connection._client._channels.pop(CHANNEL_ID)  # type: ignore[union-attr]

    with pytest.raises(RemovalFailed):
        await adapter.remove_publication(str(CHANNEL_ID), CARD)


def test_the_fakes_agree_on_which_webhook_is_which() -> None:
    """Guards the test above that asserts the agents' webhook was left alone:
    were both names to resolve to one fake, it would pass for the wrong
    reason."""
    agents: Any = _Webhook(_WEBHOOK_NAME)
    publications: Any = _Webhook(_PUBLICATION_WEBHOOK_NAME)

    assert agents.id != publications.id

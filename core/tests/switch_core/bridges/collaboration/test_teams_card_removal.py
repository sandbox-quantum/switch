"""Teams-specific `remove_publication` edge cases (shared contract in `test_card_removal_contract.py`)."""

from __future__ import annotations

import pytest

from switch_core.bridges.collaboration.adapter import RemovalFailed
from switch_core.bridges.collaboration.teams.adapter import _publication_ref
from switch_core.bridges.collaboration.teams.connector import (
    BotConnectorConflict,
    BotConnectorGone,
)

from .test_teams_sdk_only import CHANNEL, ROOT, SERVICE_URL, _teams

CONVERSATION = f"{CHANNEL};messageid={ROOT}"
CARD = "card-1"
CARRIED = _publication_ref(SERVICE_URL, CONVERSATION, CARD)


async def test_nothing_at_a_rebuilt_address_is_not_a_card_that_is_gone() -> None:
    """A bare message id has no address of its own, so one is guessed from the
    channel. A 404 against a guess says the guess may be wrong, and an outcome
    that cannot be told apart from a bad address must not retire the card."""
    adapter, connector = _teams()
    connector.fail_delete = BotConnectorGone("gone", status=404, retry_after=None)

    with pytest.raises(RemovalFailed):
        await adapter.remove_publication(CHANNEL, "MSG1")


async def test_something_else_writing_first_is_owed_rather_than_waited_out() -> None:
    """A 412 is contention over a dependency, and Teams names no interval with
    it. A second of invented backoff would come back shorter than the interval
    the cleanup had already grown to, and reset the growth each time round, so
    a channel conflicting persistently would be retried hardest."""
    adapter, connector = _teams()
    connector.fail_delete = BotConnectorConflict("busy", status=412, retry_after=None)

    with pytest.raises(RemovalFailed):
        await adapter.remove_publication(CHANNEL, CARRIED)


async def test_a_card_in_a_chat_is_taken_back_from_the_chat_itself() -> None:
    """A chat is its own conversation, and it is the layout that deletes
    cleanly rather than leaving a tombstone."""
    adapter, connector = _teams(chat=True)
    chat_card = _publication_ref(SERVICE_URL, "a:1chat", CARD)

    await adapter.remove_publication("a:1chat", chat_card)

    assert connector.deletes[0]["conversation_id"] == "a:1chat"

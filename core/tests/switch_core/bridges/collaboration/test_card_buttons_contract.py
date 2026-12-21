"""Shared card-button contract across Discord, Mattermost, and Teams.

Each adapter draws numbered pressable controls for an open permission card,
drops them when the card cannot be answered here, when the post is a turn
status, when the bridge has no interaction handler, or when the card settles,
and routes a press back as an `InboundInteraction` whose position resolves
against the posted form. Platform-specific payload shapes, signing, modals,
and refusal handling remain in each adapter's own `test_*_card_buttons.py`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

import pytest

from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.session.form import (
    posted_form,
    resolve_pressed_position,
)
from switch_core.bridges.collaboration.session.renderers import parse_answer_position
from switch_core.sessions.contract import ApprovalResult

from . import (
    test_discord_card_buttons as discord_cb,
)
from . import (
    test_mattermost_card_buttons as mattermost_cb,
)
from . import (
    test_teams_card_buttons as teams_cb,
)
from .test_discord_sdk_only import (
    CHANNEL_ID as DISCORD_CHANNEL_ID,
)
from .test_discord_sdk_only import (
    ROOT_MESSAGE_ID as DISCORD_ROOT_ID,
)
from .test_discord_sdk_only import (
    _activity as _discord_activity,
)
from .test_discord_sdk_only import (
    _card as _discord_card,
)
from .test_discord_sdk_only import (
    _guild_setup as _discord_guild_setup,
)
from .test_mattermost_press import (
    CHANNEL as MATTERMOST_CHANNEL,
)
from .test_mattermost_press import (
    _adapter as _mattermost_adapter,
)
from .test_mattermost_press import (
    _body as _mattermost_body,
)
from .test_mattermost_sdk_only import (
    _activity as _mattermost_activity,
)
from .test_mattermost_sdk_only import (
    _card as _mattermost_card,
)
from .test_teams_adapter import _card_text as _teams_card_text
from .test_teams_sdk_only import (
    AGENT as TEAMS_AGENT,
)
from .test_teams_sdk_only import (
    CHANNEL as TEAMS_CHANNEL,
)
from .test_teams_sdk_only import (
    ROOT as TEAMS_ROOT,
)
from .test_teams_sdk_only import (
    _activity as _teams_activity,
)
from .test_teams_sdk_only import (
    _card as _teams_card,
)
from .test_teams_sdk_only import (
    _teams as _teams_setup,
)


@dataclass
class CardButtonsHarness:
    platform: str
    post_open_card: Callable[..., Awaitable[tuple[Any, str]]]
    post_clipped_card: Callable[[], Awaitable[str]] | None
    update_card: Callable[[str, Any], Awaitable[None]]
    post_status: Callable[[], Awaitable[None]]
    posted_button_labels: Callable[[], list[str]]
    edited_button_labels: Callable[[], list[str]]
    press_button: Callable[[int, str], Awaitable[list[InboundInteraction]]]


def _discord_harness(*, with_handler: bool = True) -> CardButtonsHarness:
    if with_handler:
        adapter, _channel, thread, webhook, seen = discord_cb._answering()
    else:
        adapter, _channel, thread, webhook = _discord_guild_setup()
        seen = []
    root = f"{DISCORD_CHANNEL_ID}:{DISCORD_ROOT_ID}"

    async def post_open_card(**kwargs: Any) -> tuple[Any, str]:
        card = await _discord_card(**kwargs)
        ref = await adapter.post_rich(str(DISCORD_CHANNEL_ID), "my-agent", card, root)
        return card, ref

    async def update_card(ref: str, card: Any) -> None:
        await adapter.update_rich(str(DISCORD_CHANNEL_ID), "my-agent", ref, card, root)

    async def post_status() -> None:
        await adapter.post_rich(
            str(DISCORD_CHANNEL_ID), "my-agent", _discord_activity(), None
        )

    def posted_button_labels() -> list[str]:
        return [label for label, _cid in discord_cb._buttons(webhook.sent[0])]

    def edited_button_labels() -> list[str]:
        return [label for label, _cid in discord_cb._buttons(webhook.edits[0])]

    async def press_button(index: int, _ref: str) -> list[InboundInteraction]:
        _label, custom_id = discord_cb._buttons(webhook.sent[0])[index]
        await adapter._handle_interaction(
            discord_cb._Interaction(
                custom_id, channel=thread, message=discord_cb._message(thread)
            )
        )
        return list(seen)

    return CardButtonsHarness(
        platform="discord",
        post_open_card=post_open_card,
        post_clipped_card=None,
        update_card=update_card,
        post_status=post_status,
        posted_button_labels=posted_button_labels,
        edited_button_labels=edited_button_labels,
        press_button=press_button,
    )


def _mattermost_harness(*, with_handler: bool = True) -> CardButtonsHarness:
    if with_handler:
        adapter, seen = mattermost_cb._handled()
    else:
        adapter = _mattermost_adapter()
        seen = []

    async def post_open_card(**kwargs: Any) -> tuple[Any, str]:
        card = await _mattermost_card(**kwargs)
        ref = await adapter.post_rich(MATTERMOST_CHANNEL, "worker", card, "root-1")
        return card, ref

    async def post_clipped_card() -> str:
        card = await _mattermost_card()
        clipped = card.request.model_copy(
            update={
                "content": card.request.content.model_copy(
                    update={"detail": "Deletes the production volume. " * 2000}
                )
            }
        )
        await adapter.post_rich(
            MATTERMOST_CHANNEL, "worker", replace(card, request=clipped), "root-1"
        )
        return str(mattermost_cb._created(adapter)["message"])

    async def update_card(ref: str, card: Any) -> None:
        await adapter.update_rich(MATTERMOST_CHANNEL, "worker", ref, card, "root-1")

    async def post_status() -> None:
        await adapter.post_rich(
            MATTERMOST_CHANNEL,
            "worker",
            _mattermost_activity(publication_token="tok-turn"),
            "root-1",
        )

    def posted_button_labels() -> list[str]:
        return [
            str(b["name"])
            for b in mattermost_cb._buttons(mattermost_cb._created(adapter))
        ]

    def edited_button_labels() -> list[str]:
        return [
            str(b["name"])
            for b in mattermost_cb._buttons(mattermost_cb._patched(adapter))
        ]

    async def press_button(index: int, ref: str) -> list[InboundInteraction]:
        context = mattermost_cb._buttons(mattermost_cb._created(adapter))[index][
            "integration"
        ]["context"]
        assert (
            await adapter._handle_callback(_mattermost_body(context, post_id=ref)) == {}
        )
        return list(seen)

    return CardButtonsHarness(
        platform="mattermost",
        post_open_card=post_open_card,
        post_clipped_card=post_clipped_card,
        update_card=update_card,
        post_status=post_status,
        posted_button_labels=posted_button_labels,
        edited_button_labels=edited_button_labels,
        press_button=press_button,
    )


def _teams_harness(*, with_handler: bool = True) -> CardButtonsHarness:
    if with_handler:
        adapter, connector, seen = teams_cb._handled()
    else:
        adapter, connector = _teams_setup()
        seen = []

    async def post_open_card(**kwargs: Any) -> tuple[Any, str]:
        card = await _teams_card(**kwargs)
        ref = await adapter.post_rich(TEAMS_CHANNEL, TEAMS_AGENT, card, TEAMS_ROOT)
        return card, ref

    async def post_clipped_card() -> str:
        card = await _teams_card()
        clipped = card.request.model_copy(
            update={
                "content": card.request.content.model_copy(
                    update={"detail": "Deletes the production volume. " * 2000}
                )
            }
        )
        await adapter.post_rich(
            TEAMS_CHANNEL, TEAMS_AGENT, replace(card, request=clipped), TEAMS_ROOT
        )
        return _teams_card_text(teams_cb._posted(connector))

    async def update_card(ref: str, card: Any) -> None:
        await adapter.update_rich(TEAMS_CHANNEL, TEAMS_AGENT, ref, card, TEAMS_ROOT)

    async def post_status() -> None:
        await adapter.post_rich(
            TEAMS_CHANNEL, TEAMS_AGENT, _teams_activity(), TEAMS_ROOT
        )

    def posted_button_labels() -> list[str]:
        return [
            title for title, _data in teams_cb._buttons(teams_cb._posted(connector))
        ]

    def edited_button_labels() -> list[str]:
        return [
            title for title, _data in teams_cb._buttons(teams_cb._edited(connector))
        ]

    async def press_button(index: int, _ref: str) -> list[InboundInteraction]:
        assert (
            await adapter._dispatch_activity(teams_cb._press(index + 1))
            == teams_cb.PRESS_TAKEN
        )
        return list(seen)

    return CardButtonsHarness(
        platform="teams",
        post_open_card=post_open_card,
        post_clipped_card=post_clipped_card,
        update_card=update_card,
        post_status=post_status,
        posted_button_labels=posted_button_labels,
        edited_button_labels=edited_button_labels,
        press_button=press_button,
    )


_FACTORIES: dict[str, Callable[..., CardButtonsHarness]] = {
    "discord": _discord_harness,
    "mattermost": _mattermost_harness,
    "teams": _teams_harness,
}

_ALL_PLATFORMS = pytest.mark.parametrize("platform", ["discord", "mattermost", "teams"])
_CLIPPED_PLATFORMS = pytest.mark.parametrize("platform", ["mattermost", "teams"])


@_ALL_PLATFORMS
async def test_open_card_offers_a_button_for_every_option(platform: str) -> None:
    harness = _FACTORIES[platform]()

    await harness.post_open_card()

    assert harness.posted_button_labels() == ["1. Allow once", "2. Deny"]


@_ALL_PLATFORMS
async def test_settled_card_is_redrawn_without_buttons(platform: str) -> None:
    harness = _FACTORIES[platform]()
    card, ref = await harness.post_open_card()

    settled = replace(
        card, request=card.request.model_copy(update={"state": "resolved"})
    )
    await harness.update_card(ref, settled)

    assert harness.posted_button_labels() != []
    assert harness.edited_button_labels() == []


@_ALL_PLATFORMS
async def test_unavailable_card_offers_no_buttons(platform: str) -> None:
    harness = _FACTORIES[platform]()

    await harness.post_open_card(unavailable_reason="Answer this one in the Console.")

    assert harness.posted_button_labels() == []


@_ALL_PLATFORMS
async def test_status_activity_offers_no_buttons(platform: str) -> None:
    harness = _FACTORIES[platform]()

    await harness.post_status()

    assert harness.posted_button_labels() == []


@_ALL_PLATFORMS
async def test_bridge_without_interaction_handler_draws_no_buttons(
    platform: str,
) -> None:
    harness = _FACTORIES[platform](with_handler=False)

    await harness.post_open_card()

    assert harness.posted_button_labels() == []


@_ALL_PLATFORMS
async def test_pressing_a_button_resolves_to_the_pressed_option(platform: str) -> None:
    harness = _FACTORIES[platform]()
    card, ref = await harness.post_open_card()

    seen = await harness.press_button(1, ref)

    assert len(seen) == 1
    interaction = seen[0]
    assert interaction.value == card.reference.token
    if platform != "discord":
        assert interaction.message_ref == ref
    answer = resolve_pressed_position(
        posted_form(card.request),
        parse_answer_position(interaction.action_id) or 0,
    )
    assert isinstance(answer, ApprovalResult)
    assert answer.option_id == card.request.content.options[1].option_id


@_CLIPPED_PLATFORMS
async def test_clipped_card_offers_no_buttons(platform: str) -> None:
    harness = _FACTORIES[platform]()
    assert harness.post_clipped_card is not None

    body_text = await harness.post_clipped_card()

    assert "cannot be answered from this message" in body_text
    assert harness.posted_button_labels() == []

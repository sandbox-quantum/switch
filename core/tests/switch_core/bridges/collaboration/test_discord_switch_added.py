"""Switch added to a Discord channel.

Discord has no "add the app to a channel": the bot is in every channel its
roles and the channel's overwrites let it see. A text channel it can post in
from the moment it exists, or a private channel opened up to it later, is
Switch added there, as adding the app is on other platforms: once a short
wait has passed (a channel Switch creates for a room is recorded against it by
then), the bridge is told, and the channel gets its room and welcome.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from switch_core.bridges.collaboration.discord import adapter as discord_adapter
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
    DiscordConnectionConfig,
    bot_can_post,
    opened_to_bot,
)
from switch_core.bridges.collaboration.models import InboundAppJoin

GUILD_ID = 900


class _Permissions:
    def __init__(self, view: bool, send: bool) -> None:
        self.view_channel = view
        self.send_messages = send


class _Text(discord.TextChannel):
    """A guild text channel the bot sees with the given permissions."""

    def __init__(
        self,
        channel_id: int,
        *,
        view: bool = True,
        send: bool = True,
        private: bool = False,
        guild_id: int = GUILD_ID,
    ) -> None:
        self.id = channel_id
        self.name = f"channel-{channel_id}"
        self.guild = SimpleNamespace(  # type: ignore[assignment]
            id=guild_id, me=SimpleNamespace(id=42), default_role="everyone"
        )
        self._can = _Permissions(view, send)
        self._private = private

    def permissions_for(self, obj: Any, /) -> Any:  # type: ignore[override]
        return self._can

    def overwrites_for(self, obj: Any) -> Any:  # type: ignore[override]
        return SimpleNamespace(view_channel=False if self._private else None)


def _adapter(channels: dict[int, Any]) -> tuple[DiscordAdapter, list[InboundAppJoin]]:
    adapter = DiscordAdapter(
        config=DiscordConnectionConfig(bot_token="token", guild_id=str(GUILD_ID))
    )
    joins: list[InboundAppJoin] = []

    async def joined(join: InboundAppJoin) -> None:
        joins.append(join)

    async def get_channel(channel_id: int) -> Any:
        return channels[channel_id]

    adapter._on_app_joined = joined
    adapter._get_channel = get_channel  # type: ignore[method-assign]
    return adapter, joins


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discord_adapter, "SWITCH_ADDED_GRACE_SECONDS", 0)


async def _settled(adapter: DiscordAdapter) -> None:
    while adapter._switch_added_waits:
        await asyncio.gather(*adapter._switch_added_waits.values())


def test_what_the_bot_can_post_in() -> None:
    assert bot_can_post(_Text(1))
    assert not bot_can_post(_Text(1, view=False))
    assert not bot_can_post(_Text(1, send=False))
    # Not a text channel: a voice channel or a category is no room.
    assert not bot_can_post(SimpleNamespace(guild=SimpleNamespace(me=object())))
    assert opened_to_bot(_Text(1, view=False), _Text(1))
    assert not opened_to_bot(_Text(1), _Text(1))


async def test_a_channel_the_bot_can_post_in_is_switch_added_there() -> None:
    channel = _Text(5)
    adapter, joins = _adapter({5: channel})

    await adapter.dispatch_channel_create(channel)
    await _settled(adapter)

    assert joins == [
        InboundAppJoin(
            channel_id="5", channel_type="channel_public", channel_name="channel-5"
        )
    ]


async def test_a_private_channel_opened_to_the_bot_is_switch_added_there() -> None:
    adapter, joins = _adapter({6: _Text(6, private=True)})

    await adapter.dispatch_channel_update(
        _Text(6, view=False, private=True), _Text(6, private=True)
    )
    await _settled(adapter)

    assert [(j.channel_id, j.channel_type) for j in joins] == [("6", "channel_private")]


async def test_a_channel_the_bot_cannot_see_is_not_joined() -> None:
    hidden = _Text(7, view=False)
    adapter, joins = _adapter({7: hidden})

    await adapter.dispatch_channel_create(hidden)
    await adapter.dispatch_channel_update(_Text(7), _Text(7))
    await _settled(adapter)

    assert joins == []


async def test_another_guilds_channel_is_not_joined() -> None:
    other = _Text(8, guild_id=1)
    adapter, joins = _adapter({8: other})

    await adapter.dispatch_channel_create(other)
    await _settled(adapter)

    assert joins == []


async def test_a_channel_closed_to_the_bot_during_the_wait_is_not_joined() -> None:
    adapter, joins = _adapter({9: _Text(9, view=False)})

    await adapter.dispatch_channel_create(_Text(9))
    await _settled(adapter)

    assert joins == []


async def test_appearing_and_opening_within_the_wait_is_one_join() -> None:
    adapter, joins = _adapter({10: _Text(10)})

    await adapter.dispatch_channel_create(_Text(10))
    await adapter.dispatch_channel_update(_Text(10, view=False), _Text(10))
    await _settled(adapter)

    assert len(joins) == 1

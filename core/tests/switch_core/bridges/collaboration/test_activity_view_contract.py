"""Shared activity-view and inline-fold contracts across Discord, Mattermost,
Teams, and Telegram.

Two delivery shapes cover the four platforms:
- Inline fold (Teams, Telegram): an ended turn's tool calls and prose travel
  collapsed inside the status card/message; empty turns and request cards get
  no fold; over-long logs are cut from the front and say how much was omitted.
- Ephemeral button view (Discord, Mattermost): status and attention posts carry
  an activity button; pressing it returns a private log (never posted to the
  channel) with a read timestamp, tool calls and prose in order, truncation
  disclosure, and a clear message when the post shows no turn.

Platform-specific authorisation, signing, escaping, refresh mechanics, and
layout/schema constraints remain in each adapter's own test file.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import pytest

from switch_core.bridges.collaboration.adapter import TurnActivity
from switch_core.bridges.collaboration.discord.adapter import (
    _ACTIVITY_LABEL as DISCORD_ACTIVITY_LABEL,
)
from switch_core.bridges.collaboration.discord.adapter import (
    _ACTIVITY_VIEW_ID as DISCORD_ACTIVITY_VIEW_ID,
)
from switch_core.bridges.collaboration.mattermost.callback import (
    ACTIVITY_ACTION_ID as MATTERMOST_ACTIVITY_ACTION_ID,
)
from switch_core.bridges.collaboration.mattermost.callback import (
    ACTIVITY_LABEL as MATTERMOST_ACTIVITY_LABEL,
)
from switch_core.bridges.collaboration.session.renderers.neutral import ACTIVITY_GONE

from . import (
    test_discord_activity_view as discord_av,
)
from . import (
    test_mattermost_activity_view as mattermost_av,
)
from . import (
    test_teams_activity_fold as teams_af,
)
from . import (
    test_telegram_activity_fold as telegram_af,
)
from .session_fixtures import _item, _turn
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
    _guild_setup as _discord_guild_setup,
)
from .test_mattermost_press import CHANNEL as MATTERMOST_CHANNEL
from .test_mattermost_sdk_only import (
    _activity as _mattermost_activity,
)
from .test_mattermost_sdk_only import (
    _posts as _mattermost_posts,
)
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
    _activity as _teams_running,
)
from .test_teams_sdk_only import (
    _card as _teams_card,
)
from .test_teams_sdk_only import (
    _teams as _teams_setup,
)
from .test_telegram_adapter import _adapter as _telegram_adapter
from .test_telegram_sdk_only import (
    CHANNEL as TELEGRAM_CHANNEL,
)
from .test_telegram_sdk_only import (
    _card as _telegram_card,
)
from .test_telegram_sdk_only import (
    _running as _telegram_running,
)

# ── Inline-fold harness (Teams, Telegram) ────────────────────────────────────


@dataclass
class InlineFoldHarness:
    platform: str
    post_activity: Callable[[TurnActivity], Awaitable[str]]
    post_running: Callable[[], Awaitable[str]]
    update_activity: Callable[[str, TurnActivity], Awaitable[None]]
    post_request_card: Callable[[], Awaitable[None]]
    posted_fold_lines: Callable[[], list[str]]
    edited_fold_lines: Callable[[], list[str]]
    posted_outside_fold: Callable[[], str]
    max_fold_chars: int | None


def _teams_fold_harness() -> InlineFoldHarness:
    adapter, connector = _teams_setup()

    async def post_activity(activity: TurnActivity) -> str:
        return await adapter.post_rich(TEAMS_CHANNEL, TEAMS_AGENT, activity, TEAMS_ROOT)

    async def post_running() -> str:
        return await adapter.post_rich(
            TEAMS_CHANNEL, TEAMS_AGENT, _teams_running(), TEAMS_ROOT
        )

    async def update_activity(ref: str, activity: TurnActivity) -> None:
        await adapter.update_rich(TEAMS_CHANNEL, TEAMS_AGENT, ref, activity, TEAMS_ROOT)

    async def post_request_card() -> None:
        async def _ignore(_interaction: Any) -> None:
            return None

        adapter.set_interaction_handler(_ignore)
        await adapter.post_rich(
            TEAMS_CHANNEL, TEAMS_AGENT, await _teams_card(), TEAMS_ROOT
        )

    def posted_fold_lines() -> list[str]:
        card = teams_af._posted(connector)
        if teams_af.DETAIL_ID not in teams_af._elements(card):
            return []
        return teams_af._log_lines(card)

    def edited_fold_lines() -> list[str]:
        card = connector.updates[0]["activity"]["attachments"][0]["content"]
        if teams_af.DETAIL_ID not in teams_af._elements(card):
            return []
        return teams_af._log_lines(card)

    def posted_outside_fold() -> str:
        return str(teams_af._posted(connector)["fallbackText"])

    return InlineFoldHarness(
        platform="teams",
        post_activity=post_activity,
        post_running=post_running,
        update_activity=update_activity,
        post_request_card=post_request_card,
        posted_fold_lines=posted_fold_lines,
        edited_fold_lines=edited_fold_lines,
        posted_outside_fold=posted_outside_fold,
        max_fold_chars=2000,
    )


def _telegram_fold_harness() -> InlineFoldHarness:
    adapter = _telegram_adapter()

    async def post_activity(activity: TurnActivity) -> str:
        return await adapter.post_rich(TELEGRAM_CHANNEL, "my-agent", activity, None)

    async def post_running() -> str:
        return await adapter.post_rich(
            TELEGRAM_CHANNEL, "my-agent", _telegram_running(), None
        )

    async def update_activity(ref: str, activity: TurnActivity) -> None:
        await adapter.update_rich(TELEGRAM_CHANNEL, "my-agent", ref, activity, None)

    async def post_request_card() -> None:
        await adapter.post_rich(
            TELEGRAM_CHANNEL, "my-agent", await _telegram_card(), None
        )

    def posted_fold_lines() -> list[str]:
        return telegram_af._fold(telegram_af._sent(adapter))

    def edited_fold_lines() -> list[str]:
        return telegram_af._fold(telegram_af._last_edit(adapter))

    def posted_outside_fold() -> str:
        return telegram_af._sent(adapter).split("\n<blockquote")[0]

    return InlineFoldHarness(
        platform="telegram",
        post_activity=post_activity,
        post_running=post_running,
        update_activity=update_activity,
        post_request_card=post_request_card,
        posted_fold_lines=posted_fold_lines,
        edited_fold_lines=edited_fold_lines,
        posted_outside_fold=posted_outside_fold,
        max_fold_chars=None,
    )


_FOLD_FACTORIES: dict[str, Callable[[], InlineFoldHarness]] = {
    "teams": _teams_fold_harness,
    "telegram": _telegram_fold_harness,
}
_FOLD_PLATFORMS = pytest.mark.parametrize("platform", ["teams", "telegram"])


def _ended_turn(*titles: str) -> TurnActivity:
    items = [
        _item(itemId=f"item-{pos}", title=title)
        for pos, title in enumerate(titles, start=1)
    ]
    return TurnActivity(items, _turn("completed"))


@_FOLD_PLATFORMS
async def test_ended_turn_carries_tool_calls_folded_under_status(platform: str) -> None:
    harness = _FOLD_FACTORIES[platform]()

    await harness.post_activity(_ended_turn("Read a file", "Ran a test"))

    assert harness.posted_fold_lines() == ["⌗ ✓ Read a file", "⌗ ✓ Ran a test"]


@_FOLD_PLATFORMS
async def test_fold_arrives_on_edit_that_ends_the_turn(platform: str) -> None:
    harness = _FOLD_FACTORIES[platform]()
    ref = await harness.post_running()

    await harness.update_activity(ref, _ended_turn("Ran a test"))

    assert harness.edited_fold_lines() == ["⌗ ✓ Ran a test"]


@_FOLD_PLATFORMS
async def test_turn_with_nothing_behind_it_offers_no_fold(platform: str) -> None:
    harness = _FOLD_FACTORIES[platform]()

    await harness.post_activity(
        TurnActivity([_item(kind="assistant-message")], _turn("completed"))
    )

    assert harness.posted_fold_lines() == []


@_FOLD_PLATFORMS
async def test_agent_prose_is_in_fold_and_not_in_status(platform: str) -> None:
    harness = _FOLD_FACTORIES[platform]()
    items = [
        _item(itemId="item-1", title="Ran the tests"),
        _item(itemId="item-2", kind="assistant-message", title="", text="All green."),
    ]

    await harness.post_activity(TurnActivity(items, _turn("completed")))

    assert harness.posted_fold_lines() == ["⌗ ✓ Ran the tests", "❝ All green."]
    assert "All green." not in harness.posted_outside_fold()


@_FOLD_PLATFORMS
async def test_turn_that_only_talked_is_worth_a_fold(platform: str) -> None:
    harness = _FOLD_FACTORIES[platform]()
    said = _item(kind="assistant-message", title="", text="Fixed yesterday.")

    await harness.post_activity(TurnActivity([said], _turn("completed")))

    assert harness.posted_fold_lines() == ["❝ Fixed yesterday."]


@_FOLD_PLATFORMS
async def test_request_card_offers_options_rather_than_fold(platform: str) -> None:
    harness = _FOLD_FACTORIES[platform]()

    await harness.post_request_card()

    assert harness.posted_fold_lines() == []


@_FOLD_PLATFORMS
async def test_long_log_in_fold_is_cut_and_says_how_much(platform: str) -> None:
    harness = _FOLD_FACTORIES[platform]()

    await harness.post_activity(_ended_turn(*[f"Call {n}" for n in range(400)]))

    lines = harness.posted_fold_lines()
    assert lines[0].startswith("…")
    assert "not shown" in lines[0]
    assert lines[-1] == "⌗ ✓ Call 399"
    if harness.max_fold_chars is not None:
        assert len("\n".join(lines)) <= harness.max_fold_chars


# ── Ephemeral button-view harness (Discord, Mattermost) ──────────────────────


@dataclass
class EphemeralViewHarness:
    platform: str
    post_status: Callable[..., Awaitable[list[tuple[str, str]]]]
    press_for_snapshot: Callable[[Any], Awaitable[tuple[str, bool]]]
    expected_button: tuple[str, str]
    expected_read_stamp: Callable[[datetime], str]
    max_private_chars: Callable[[], int]
    long_item_count: int
    long_item_pad: str


def _discord_view_harness() -> EphemeralViewHarness:
    async def post_status(*, error_summary: str | None = None) -> list[tuple[str, str]]:
        adapter, _channel, _thread, webhook = _discord_guild_setup()
        discord_av._resolving(adapter, discord_av._snapshot())
        activity = _discord_activity()
        if error_summary is not None:
            activity = replace(activity, error_summary=error_summary)
        await adapter.post_rich(
            str(DISCORD_CHANNEL_ID),
            "my-agent",
            activity,
            f"{DISCORD_CHANNEL_ID}:{DISCORD_ROOT_ID}",
        )
        return [
            (label, cid or "")
            for label, cid, _url in discord_av._buttons(webhook.sent[0])
        ]

    async def press_for_snapshot(snapshot: Any) -> tuple[str, bool]:
        adapter, channel = discord_av._guild_with({discord_av.READER_ID})
        discord_av._resolving(adapter, snapshot)
        press = discord_av._status_press(channel)
        await adapter._handle_interaction(press)  # type: ignore[arg-type]
        assert press.response.defers == [{"ephemeral": True, "thinking": True}]
        return discord_av._shown(press), channel.sent == []

    return EphemeralViewHarness(
        platform="discord",
        post_status=post_status,
        press_for_snapshot=press_for_snapshot,
        expected_button=(DISCORD_ACTIVITY_LABEL, DISCORD_ACTIVITY_VIEW_ID),
        expected_read_stamp=lambda read_at: f"Read <t:{int(read_at.timestamp())}:R>",
        max_private_chars=lambda: 2000,
        long_item_count=60,
        long_item_pad=" " + "x" * 300,
    )


def _mattermost_view_harness() -> EphemeralViewHarness:
    async def post_status(*, error_summary: str | None = None) -> list[tuple[str, str]]:
        adapter, _ = mattermost_av._viewer()
        activity = (
            _mattermost_activity(error_summary=error_summary)
            if error_summary is not None
            else _mattermost_activity()
        )
        await adapter.post_rich(MATTERMOST_CHANNEL, "worker", activity, "root-1")
        return [
            (str(b["name"]), str(b["id"]))
            for b in mattermost_av._buttons(_mattermost_posts(adapter).created[0])
        ]

    async def press_for_snapshot(snapshot: Any) -> tuple[str, bool]:
        adapter, _ = mattermost_av._viewer()
        mattermost_av._resolving(adapter, snapshot)
        answer = await adapter._handle_callback(mattermost_av._press())
        no_public_posts = (
            _mattermost_posts(adapter).created == []
            and _mattermost_posts(adapter).patched == []
        )
        return mattermost_av._shown(answer), no_public_posts

    def max_private_chars() -> int:
        adapter, _ = mattermost_av._viewer()
        return adapter.rich_fallback_limit()

    return EphemeralViewHarness(
        platform="mattermost",
        post_status=post_status,
        press_for_snapshot=press_for_snapshot,
        expected_button=(MATTERMOST_ACTIVITY_LABEL, MATTERMOST_ACTIVITY_ACTION_ID),
        expected_read_stamp=lambda _read_at: "12:00:00 UTC",
        max_private_chars=max_private_chars,
        long_item_count=400,
        long_item_pad="",
    )


_VIEW_FACTORIES: dict[str, Callable[[], EphemeralViewHarness]] = {
    "discord": _discord_view_harness,
    "mattermost": _mattermost_view_harness,
}
_VIEW_PLATFORMS = pytest.mark.parametrize("platform", ["discord", "mattermost"])


def _view_snapshot(platform: str, **fields: Any) -> Any:
    if platform == "discord":
        return discord_av._snapshot(**fields)
    return mattermost_av._snapshot(**fields)


@_VIEW_PLATFORMS
async def test_status_post_offers_activity_button(platform: str) -> None:
    harness = _VIEW_FACTORIES[platform]()

    buttons = await harness.post_status()

    assert buttons == [harness.expected_button]


@_VIEW_PLATFORMS
async def test_attention_post_offers_activity_button(platform: str) -> None:
    harness = _VIEW_FACTORIES[platform]()

    buttons = await harness.post_status(error_summary="The session needs attention.")

    assert buttons == [harness.expected_button]


@_VIEW_PLATFORMS
async def test_press_returns_private_log_without_posting_to_channel(
    platform: str,
) -> None:
    harness = _VIEW_FACTORIES[platform]()

    shown, stayed_private = await harness.press_for_snapshot(_view_snapshot(platform))

    assert "Ran the tests" in shown
    assert stayed_private is True


@_VIEW_PLATFORMS
async def test_private_log_says_when_it_was_read(platform: str) -> None:
    harness = _VIEW_FACTORIES[platform]()
    read_at = datetime(2026, 9, 16, 12, 0, tzinfo=UTC)

    shown, _ = await harness.press_for_snapshot(
        _view_snapshot(platform, read_at=read_at)
    )

    assert harness.expected_read_stamp(read_at) in shown


@_VIEW_PLATFORMS
async def test_private_log_carries_agent_prose_and_tool_calls_in_order(
    platform: str,
) -> None:
    harness = _VIEW_FACTORIES[platform]()
    items = [
        _item(
            itemId="a", kind="tool-activity", title="Ran the tests", status="completed"
        ),
        _item(
            itemId="b",
            kind="assistant-message",
            title="",
            text="Both write to the same fixture user.",
            status="completed",
        ),
    ]

    shown, _ = await harness.press_for_snapshot(_view_snapshot(platform, items=items))

    assert shown.splitlines()[1:3] == [
        "⌗ ✓ Ran the tests",
        "❝ Both write to the same fixture user.",
    ]


@_VIEW_PLATFORMS
async def test_long_private_log_is_cut_and_says_how_much(platform: str) -> None:
    harness = _VIEW_FACTORIES[platform]()
    items = [
        _item(
            itemId=f"i{n}",
            kind="tool-activity",
            title=f"Call {n}{harness.long_item_pad}",
        )
        for n in range(harness.long_item_count)
    ]

    shown, _ = await harness.press_for_snapshot(_view_snapshot(platform, items=items))

    assert len(shown) <= harness.max_private_chars()
    assert "not shown." in shown
    assert f"Call {harness.long_item_count - 1}" in shown


@_VIEW_PLATFORMS
async def test_post_showing_no_turn_says_so_rather_than_nothing(platform: str) -> None:
    harness = _VIEW_FACTORIES[platform]()

    shown, stayed_private = await harness.press_for_snapshot(None)

    assert shown == ACTIVITY_GONE
    assert stayed_private is True

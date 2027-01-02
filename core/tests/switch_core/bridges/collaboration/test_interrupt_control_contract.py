"""Shared interrupt-control contract across Discord, Teams, Telegram, and Mattermost.

Every rich-card adapter offering a Stop control on a turn's status message must
satisfy the same contract:
1. A running turn with `interrupt_turn_id` draws a Stop control bound to that turn.
2. A queued turn with `interrupt_turn_id` draws a Stop control bound to the
   running turn in front of it.
3. A turn with `interrupt_turn_id=None` draws no Stop control.
4. A finished turn (`status="completed"`) draws no Stop control.
5. An adapter with no interaction handler / callback destination draws no Stop control.
6. A queued turn with a Stop control includes `INTERRUPT_QUEUED_NOTE` in its body;
   a running turn does not.
7. A queued turn without a Stop control omits `INTERRUPT_QUEUED_NOTE`.
8. Redrawing an ended turn removes the Stop control.
9. Redrawing a queued turn once it starts repoints the Stop control to the new turn.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pytest

from switch_core.bridges.collaboration.adapter import TurnActivity
from switch_core.bridges.collaboration.discord.adapter import (
    DiscordAdapter,
)
from switch_core.bridges.collaboration.discord.adapter import (
    _interrupt_id as _discord_interrupt_id,
)
from switch_core.bridges.collaboration.mattermost.callback import (
    CONTEXT_KEY as MM_CONTEXT_KEY,
)
from switch_core.bridges.collaboration.mattermost.callback import (
    INTERRUPT_ACTION_ID as MM_INTERRUPT_ACTION_ID,
)
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.session.renderers import (
    INTERRUPT_LABEL,
    INTERRUPT_QUEUED_NOTE,
)
from switch_core.bridges.collaboration.teams.cards import (
    INTERRUPT_VERB as TEAMS_INTERRUPT_VERB,
)
from switch_core.bridges.collaboration.telegram.adapter import (
    _interrupt_data as _tg_interrupt_data,
)

from .session_fixtures import _item, _turn
from .test_discord_activity_view import _resolving as _discord_resolving
from .test_discord_activity_view import _snapshot as _discord_snapshot
from .test_discord_card_buttons import _buttons as _discord_buttons
from .test_discord_card_buttons import _handled as _discord_handled
from .test_discord_sdk_only import (
    CHANNEL_ID as DISCORD_CHANNEL_ID,
)
from .test_discord_sdk_only import (
    ROOT_MESSAGE_ID as DISCORD_ROOT_ID,
)
from .test_discord_sdk_only import (
    _guild_setup as _discord_guild_setup,
)
from .test_mattermost_activity_view import _buttons as _mm_buttons
from .test_mattermost_press import CHANNEL as MM_CHANNEL
from .test_mattermost_press import _adapter as _mm_adapter
from .test_mattermost_press import _record as _mm_record
from .test_mattermost_sdk_only import _posts as _mm_posts
from .test_teams_adapter import _card_text as _teams_card_text
from .test_teams_card_buttons import _handled as _teams_handled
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
    _teams as _teams_setup,
)
from .test_telegram_adapter import _adapter as _tg_adapter
from .test_telegram_sdk_only import (
    CHANNEL as TG_CHANNEL,
)
from .test_telegram_sdk_only import (
    _edited as _tg_edited,
)
from .test_telegram_sdk_only import (
    _keyboard as _tg_keyboard,
)
from .test_telegram_sdk_only import (
    _posted as _tg_posted,
)

RUNNING_TURN = "turn-running"
OTHER_TURN = "turn-next"


def _activity(status: str = "running", **fields: Any) -> TurnActivity:
    items = [_item(kind="assistant-message", title="", text="Looking now.")]
    defaults: dict[str, Any] = {"interrupt_turn_id": RUNNING_TURN}
    return TurnActivity(items, _turn(status), **{**defaults, **fields})


@dataclass(frozen=True)
class DrawnStatus:
    stop_turns: list[str]
    body_text: str


@dataclass(frozen=True)
class InterruptHarness:
    name: str
    post: Callable[[TurnActivity, bool], Awaitable[DrawnStatus]]
    post_then_redraw: Callable[[TurnActivity, TurnActivity], Awaitable[DrawnStatus]]


# ── Discord harness ───────────────────────────────────────────────────────────

_DISCORD_THREAD_REF = f"{DISCORD_CHANNEL_ID}:{DISCORD_ROOT_ID}"


def _discord_extract(payload: dict[str, Any]) -> DrawnStatus:
    stops = [
        cid for label, cid in _discord_buttons(payload) if label == INTERRUPT_LABEL
    ]
    # Decode turn id from custom_id using the exact encoder prefix.
    prefix = _discord_interrupt_id("")
    turns = [cid.removeprefix(prefix) for cid in stops]
    body = payload.get("content") or ""
    if not body and payload.get("embeds"):
        body = payload["embeds"][0].description or ""
    return DrawnStatus(stop_turns=turns, body_text=body)


def _discord_stopper(*, wired: bool) -> tuple[DiscordAdapter, Any]:
    adapter, _channel, _thread, webhook = _discord_guild_setup()
    _discord_resolving(adapter, _discord_snapshot())
    if wired:
        _discord_handled(adapter)
    return adapter, webhook


async def _discord_post(content: TurnActivity, wired: bool) -> DrawnStatus:
    adapter, webhook = _discord_stopper(wired=wired)
    await adapter.post_rich(
        str(DISCORD_CHANNEL_ID), "my-agent", content, _DISCORD_THREAD_REF
    )
    return _discord_extract(webhook.sent[0])


async def _discord_post_then_redraw(
    first: TurnActivity, second: TurnActivity
) -> DrawnStatus:
    adapter, webhook = _discord_stopper(wired=True)
    ref = await adapter.post_rich(
        str(DISCORD_CHANNEL_ID), "my-agent", first, _DISCORD_THREAD_REF
    )
    await adapter.update_rich(str(DISCORD_CHANNEL_ID), "my-agent", ref, second, None)
    return _discord_extract(webhook.edits[-1])


DISCORD_HARNESS = InterruptHarness(
    name="discord",
    post=_discord_post,
    post_then_redraw=_discord_post_then_redraw,
)


# ── Teams harness ─────────────────────────────────────────────────────────────


def _teams_extract(activity: dict[str, Any]) -> DrawnStatus:
    card = activity["attachments"][0]["content"]
    actions = [
        dict(action)
        for block in card["body"]
        if block.get("type") == "ActionSet"
        for action in block["actions"]
    ]
    turns = [
        action["data"]["switchInterrupt"]["turn"]
        for action in actions
        if action.get("verb") == TEAMS_INTERRUPT_VERB
    ]
    return DrawnStatus(stop_turns=turns, body_text=_teams_card_text(activity))


async def _teams_post(content: TurnActivity, wired: bool) -> DrawnStatus:
    if wired:
        adapter, connector, _ = _teams_handled()
    else:
        adapter, connector = _teams_setup()
    await adapter.post_rich(TEAMS_CHANNEL, TEAMS_AGENT, content, TEAMS_ROOT)
    return _teams_extract(dict(connector.sends[0]["activity"]))


async def _teams_post_then_redraw(
    first: TurnActivity, second: TurnActivity
) -> DrawnStatus:
    adapter, connector, _ = _teams_handled()
    ref = await adapter.post_rich(TEAMS_CHANNEL, TEAMS_AGENT, first, TEAMS_ROOT)
    await adapter.update_rich(TEAMS_CHANNEL, TEAMS_AGENT, ref, second, TEAMS_ROOT)
    return _teams_extract(dict(connector.updates[-1]["activity"]))


TEAMS_HARNESS = InterruptHarness(
    name="teams",
    post=_teams_post,
    post_then_redraw=_teams_post_then_redraw,
)


# ── Telegram harness ──────────────────────────────────────────────────────────


def _tg_extract(message: dict[str, Any]) -> DrawnStatus:
    markup = message.get("reply_markup")
    prefix = _tg_interrupt_data("")
    turns = (
        [
            data.removeprefix(prefix)
            for label, data in _tg_keyboard(markup)
            if label == INTERRUPT_LABEL
        ]
        if markup is not None
        else []
    )
    return DrawnStatus(stop_turns=turns, body_text=message.get("text", ""))


def _tg_stopper(*, wired: bool) -> Any:
    adapter = _tg_adapter()
    if wired:

        async def _ignore(_interaction: InboundInteraction) -> None:
            return None

        adapter.set_interaction_handler(_ignore)
    return adapter


async def _tg_post(content: TurnActivity, wired: bool) -> DrawnStatus:
    adapter = _tg_stopper(wired=wired)
    await adapter.post_rich(TG_CHANNEL, "my-agent", content, None)
    return _tg_extract(_tg_posted(adapter))


async def _tg_post_then_redraw(
    first: TurnActivity, second: TurnActivity
) -> DrawnStatus:
    adapter = _tg_stopper(wired=True)
    ref = await adapter.post_rich(TG_CHANNEL, "my-agent", first, None)
    adapter._rich_drawn_at.clear()
    await adapter.update_rich(TG_CHANNEL, "my-agent", ref, second, None)
    return _tg_extract(_tg_edited(adapter))


TELEGRAM_HARNESS = InterruptHarness(
    name="telegram",
    post=_tg_post,
    post_then_redraw=_tg_post_then_redraw,
)


# ── Mattermost harness ────────────────────────────────────────────────────────


def _mm_extract(post: dict[str, Any]) -> DrawnStatus:
    turns = [
        b["integration"]["context"][MM_CONTEXT_KEY]["turn"]
        for b in _mm_buttons(post)
        if b["id"] == MM_INTERRUPT_ACTION_ID
    ]
    return DrawnStatus(stop_turns=turns, body_text=post.get("message", ""))


async def _mm_post(content: TurnActivity, wired: bool) -> DrawnStatus:
    adapter = _mm_adapter() if wired else _mm_adapter(callback_base_url=None)
    if wired:
        _mm_record(adapter)
    await adapter.post_rich(MM_CHANNEL, "worker", content, "root-1")
    return _mm_extract(_mm_posts(adapter).created[0])


async def _mm_post_then_redraw(
    first: TurnActivity, second: TurnActivity
) -> DrawnStatus:
    adapter = _mm_adapter()
    _mm_record(adapter)
    ref = await adapter.post_rich(MM_CHANNEL, "worker", first, "root-1")
    await adapter.update_rich(MM_CHANNEL, "worker", ref, second, "root-1")
    return _mm_extract(_mm_posts(adapter).stored[ref])


MATTERMOST_HARNESS = InterruptHarness(
    name="mattermost",
    post=_mm_post,
    post_then_redraw=_mm_post_then_redraw,
)


HARNESSES = (
    DISCORD_HARNESS,
    TEAMS_HARNESS,
    TELEGRAM_HARNESS,
    MATTERMOST_HARNESS,
)


# ── Shared contract tests ─────────────────────────────────────────────────────


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_running_turn_is_offered_stop_control(h: InterruptHarness) -> None:
    drawn = await h.post(_activity("running"), True)
    assert drawn.stop_turns == [RUNNING_TURN]


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_queued_turn_control_carries_running_turn(h: InterruptHarness) -> None:
    drawn = await h.post(_activity("queued"), True)
    assert drawn.stop_turns == [RUNNING_TURN]


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_nothing_to_stop_draws_no_control(h: InterruptHarness) -> None:
    drawn = await h.post(_activity("running", interrupt_turn_id=None), True)
    assert drawn.stop_turns == []


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_finished_turn_draws_no_control(h: InterruptHarness) -> None:
    drawn = await h.post(_activity("completed"), True)
    assert drawn.stop_turns == []


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_no_control_when_press_has_nowhere_to_land(h: InterruptHarness) -> None:
    drawn = await h.post(_activity("running"), False)
    assert drawn.stop_turns == []


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_queued_turn_shows_note_and_running_turn_does_not(
    h: InterruptHarness,
) -> None:
    queued = await h.post(_activity("queued"), True)
    running = await h.post(_activity("running"), True)
    assert INTERRUPT_QUEUED_NOTE in queued.body_text
    assert INTERRUPT_QUEUED_NOTE not in running.body_text


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_queued_note_omitted_without_stop_control(h: InterruptHarness) -> None:
    drawn = await h.post(_activity("queued", interrupt_turn_id=None), True)
    assert drawn.stop_turns == []
    assert INTERRUPT_QUEUED_NOTE not in drawn.body_text


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_control_comes_off_when_turn_ends(h: InterruptHarness) -> None:
    drawn = await h.post_then_redraw(
        _activity("running"),
        _activity("completed", interrupt_turn_id=None),
    )
    assert drawn.stop_turns == []


@pytest.mark.parametrize("h", HARNESSES, ids=lambda h: h.name)
async def test_queued_turn_starting_repoints_control(h: InterruptHarness) -> None:
    drawn = await h.post_then_redraw(
        _activity("queued", interrupt_turn_id=RUNNING_TURN),
        _activity("running", interrupt_turn_id=OTHER_TURN),
    )
    assert drawn.stop_turns == [OTHER_TURN]

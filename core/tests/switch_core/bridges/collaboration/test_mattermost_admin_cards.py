"""Switch's own notices with buttons under them on Mattermost (`admin_card`):
posted as `admin_message` posts, the buttons signed as an agent card's are,
pressed back through the callback, and redrawn from nothing but the arguments.

Mattermost hands a post back without its actions' integrations, so a redraw
signs every button again rather than keeping any from the post."""

from __future__ import annotations

import copy
import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from mattermostdriver.exceptions import InvalidOrMissingParameters

from switch_core.bridges.agent.agent_change_requests import again_card, notice_card
from switch_core.bridges.collaboration.mattermost.adapter import MattermostAdapter
from switch_core.bridges.collaboration.mattermost.callback import (
    CardPress,
    read_press,
)
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.ui_spec import UISpec, parse_ui_spec, pressed_button

from .test_mattermost_press import CHANNEL, HANDLE, USER, _adapter, _key, _record
from .test_mattermost_sdk_only import _FakePosts, _posts

NOTICE = parse_ui_spec(notice_card("nonce-1"))
NOTICE_TEXT = "**helper** wants to change **builder**\n\nOnly ada can approve"
TYPED = "ada can reply `!agent-change builder confirm` or `… drop` within 10 minutes."
EXPIRES = datetime(2027, 1, 15, 8, 0, tzinfo=UTC)
HELPER = "6f1c2d3e-0000-4000-8000-000000000001"
REVIEWER = "6f1c2d3e-0000-4000-8000-000000000002"
INVITES = parse_ui_spec(
    {
        "root": "card",
        "elements": {
            "card": {"type": "Card", "props": {}, "children": ["why", "actions"]},
            "why": {
                "type": "Text",
                "props": {"content": "Not drawn: the notice says it."},
                "children": [],
            },
            "actions": {
                "type": "Actions",
                "props": {},
                "children": ["helper", "reviewer"],
            },
            "helper": {
                "type": "Button",
                "props": {"id": "helper", "label": "Invite Helper", "value": HELPER},
                "children": [],
            },
            "reviewer": {
                "type": "Button",
                "props": {
                    "id": "reviewer",
                    "label": "Invite Reviewer",
                    "value": REVIEWER,
                },
                "children": [],
            },
        },
    }
)


def _channel(adapter: MattermostAdapter, kind: str = "O") -> None:
    driver: Any = adapter._admin_driver
    driver.channels.described[CHANNEL] = {"id": CHANNEL, "type": kind}


async def _post(
    adapter: MattermostAdapter,
    spec: UISpec = NOTICE,
    content: str = NOTICE_TEXT,
    root: str | None = "root-1",
    expires_at: datetime | None = EXPIRES,
) -> str | None:
    return await adapter.admin_card(
        CHANNEL, content, spec, root, fallback=TYPED, expires_at=expires_at
    )


def _actions(post: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        action
        for attachment in post["props"].get("attachments") or []
        for action in attachment.get("actions") or []
    ]


def _signed(action: dict[str, Any]) -> tuple[str, str, str]:
    context = action["integration"]["context"]["switch"]
    return context["channel"], context["action"], context["value"]


def _body_for(action: dict[str, Any], ref: str) -> dict[str, Any]:
    return {
        "user_id": USER,
        "post_id": ref,
        "channel_id": CHANNEL,
        "context": copy.deepcopy(action["integration"]["context"]),
    }


def _strip_integrations(posts: _FakePosts, ref: str) -> None:
    """As Mattermost hands a post back to any client, this bridge included."""
    for action in _actions(posts.stored[ref]):
        action.pop("integration", None)


# ── Posting ──────────────────────────────────────────────────────────────────


async def test_the_notice_posts_as_the_admin_bot_with_an_action_per_button() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)

    ref = await _post(adapter)

    posts = _posts(adapter)
    [post] = posts.created
    assert ref == "post-1"
    assert adapter.draws_admin_cards() is True
    assert posts.created_by == ["admin-bot"]
    assert post["message"] == adapter.translate_outbound(NOTICE_TEXT)
    assert "!agent-change" not in post["message"]
    assert post["root_id"] == "root-1"
    [attachment] = post["props"]["attachments"]
    assert attachment["footer"] == "Expires at 08:00 UTC"
    approve, drop = attachment["actions"]
    assert [(a["id"], a["type"], a["name"], a["style"]) for a in (approve, drop)] == [
        ("switchui0", "button", "Approve", "primary"),
        ("switchui1", "button", "Drop", "danger"),
    ]
    assert approve["integration"]["url"].endswith("/callback")
    assert [_signed(a) for a in (approve, drop)] == [
        (CHANNEL, "switch.ui:confirm", "nonce-1"),
        (CHANNEL, "switch.ui:drop", "nonce-1"),
    ]


async def test_only_the_cards_buttons_are_drawn_each_by_its_action_and_value() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)

    await _post(adapter, INVITES, "**Helper** isn't in this room.", None, None)

    [post] = _posts(adapter).created
    assert "root_id" not in post
    assert post["props"]["attachments"] == [{"actions": _actions(post)}]
    assert [(a["name"], *_signed(a)[1:]) for a in _actions(post)] == [
        ("Invite Helper", "switch.ui:helper", HELPER),
        ("Invite Reviewer", "switch.ui:reviewer", REVIEWER),
    ]


async def test_in_a_direct_message_it_goes_out_as_admin_message_would() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter, "D")

    async def agents(channel_id: str) -> list[str]:
        return ["worker"]

    adapter.get_channel_agent_names = agents  # type: ignore[method-assign]

    await _post(adapter, content="Approve the change?", root=None)

    posts = _posts(adapter)
    [post] = posts.created
    assert posts.created_by == ["worker"]
    assert post["message"] == "_Switch:_ Approve the change?"
    assert len(_actions(post)) == 2


async def test_without_a_callback_address_the_typed_text_is_posted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter(callback_base_url=None)
    _record(adapter)
    _channel(adapter)

    with caplog.at_level(logging.WARNING):
        ref = await _post(adapter)

    [post] = _posts(adapter).created
    assert ref == "post-1"
    assert adapter.draws_admin_cards() is False
    assert post["message"] == adapter.translate_outbound(TYPED)
    assert post["root_id"] == "root-1"
    assert "props" not in post
    assert "no callback address" in caplog.text


async def test_a_notice_longer_than_one_post_is_posted_as_its_typed_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    adapter._max_post_size = 4000
    long_notice = "\n".join(["A line of the notice."] * 300)

    with caplog.at_level(logging.WARNING):
        ref = await _post(adapter, content=long_notice)

    [post] = _posts(adapter).created
    assert ref == "post-1"
    assert post["message"] == adapter.translate_outbound(TYPED)
    assert "props" not in post
    assert "without its buttons" in caplog.text


async def test_buttons_mattermost_refuses_post_the_typed_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    posts = _posts(adapter)
    accept = posts.create_post
    tried: list[dict[str, Any]] = []

    def refuse_buttons(post: dict[str, Any]) -> dict[str, str]:
        tried.append(post)
        if "props" in post:
            raise InvalidOrMissingParameters("400 invalid action")
        return accept(post)

    posts.create_post = refuse_buttons  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING):
        ref = await _post(adapter)

    assert ref == "post-1"
    assert [("props" in post) for post in tried] == [True, False]
    assert tried[1]["message"] == adapter.translate_outbound(TYPED)
    assert tried[1]["root_id"] == "root-1"
    assert "refused the buttons" in caplog.text


async def test_a_post_whose_outcome_is_unknown_is_not_sent_again() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    posts = _posts(adapter)
    posts.create_error = TimeoutError("response lost")

    assert await _post(adapter) is None
    assert posts.created_by == ["admin-bot"]


# ── Pressing ─────────────────────────────────────────────────────────────────


async def test_a_press_reaches_the_handler_as_the_buttons_action_on_the_post() -> None:
    adapter = _adapter()
    seen = _record(adapter)
    _channel(adapter)
    ref = await _post(adapter, INVITES)
    assert ref is not None
    reviewer = _actions(_posts(adapter).created[0])[1]

    assert isinstance(read_press([_key()], _body_for(reviewer, ref)), CardPress)
    assert await adapter._handle_callback(_body_for(reviewer, ref)) == {}

    assert seen == [
        InboundInteraction(
            channel_id=CHANNEL,
            sender_id=USER,
            sender_name=HANDLE,
            sender_display_name=HANDLE,
            action_id="switch.ui:reviewer",
            value=REVIEWER,
            message_ref=ref,
        )
    ]


async def test_a_press_on_the_agent_change_card_resolves_to_its_button() -> None:
    adapter = _adapter()
    seen = _record(adapter)
    _channel(adapter)
    spec = parse_ui_spec(notice_card("nonce-1"))
    ref = await _post(adapter, spec)
    assert ref is not None

    for action in _actions(_posts(adapter).created[0]):
        await adapter._handle_callback(_body_for(action, ref))

    pressed = [pressed_button(spec, p.action_id, p.value) for p in seen]
    assert [b.label if b else None for b in pressed] == ["Approve", "Drop"]
    assert {p.message_ref for p in seen} == {ref}


# ── Redrawing ────────────────────────────────────────────────────────────────


async def test_an_update_rewrites_the_text_and_signs_the_new_buttons() -> None:
    adapter = _adapter()
    seen = _record(adapter)
    _channel(adapter)
    ref = await _post(adapter)
    assert ref is not None
    posts = _posts(adapter)
    _strip_integrations(posts, ref)
    again = parse_ui_spec(again_card("nonce-1"))

    await adapter.update_admin_card(CHANNEL, ref, "**Expired**", again, None)

    patched_ref, patch = posts.patched[-1]
    assert patched_ref == ref
    assert patch["message"] == adapter.translate_outbound("**Expired**")
    assert patch["props"]["from_bot"] == "true"
    [attachment] = patch["props"]["attachments"]
    [ask] = attachment["actions"]
    assert set(attachment) == {"actions"}
    assert (ask["id"], ask["name"]) == ("switchui0", "Ask again")
    await adapter._handle_callback(_body_for(ask, ref))
    assert [(p.action_id, p.value) for p in seen] == [("switch.ui:again", "nonce-1")]

    await adapter.update_admin_card(CHANNEL, ref, "Waiting", NOTICE, EXPIRES)

    waiting = posts.patched[-1][1]["props"]["attachments"]
    assert [a["name"] for a in waiting[0]["actions"]] == ["Approve", "Drop"]
    assert waiting[0]["footer"] == "Expires at 08:00 UTC"


async def test_an_update_with_no_spec_takes_every_button_off() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    ref = await _post(adapter)
    assert ref is not None
    posts = _posts(adapter)

    await adapter.update_admin_card(CHANNEL, ref, "✅ Approved by ada", None, None)

    _ref, patch = posts.patched[-1]
    assert patch["message"] == adapter.translate_outbound("✅ Approved by ada")
    assert "attachments" not in patch["props"]
    assert patch["props"]["from_bot"] == "true"


async def test_an_update_needs_nothing_this_process_remembers() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter, "D")
    posts = _posts(adapter)
    posts.stored["post-elsewhere"] = {
        "id": "post-elsewhere",
        "message": "_Switch:_ asks",
        "props": {"from_bot": "true", "attachments": [{"actions": [{"id": "x"}]}]},
    }

    await adapter.update_admin_card(CHANNEL, "post-elsewhere", "Waiting", NOTICE, None)

    _ref, patch = posts.patched[-1]
    assert patch["message"] == "_Switch:_ Waiting"
    assert [a["name"] for a in _actions(patch)] == ["Approve", "Drop"]
    assert all(a["integration"]["context"]["switch"] for a in _actions(patch))


async def test_with_no_callback_address_left_an_update_drops_the_buttons(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    ref = await _post(adapter)
    assert ref is not None
    adapter._on_interaction = None

    with caplog.at_level(logging.WARNING):
        await adapter.update_admin_card(CHANNEL, ref, "Waiting", NOTICE, None)

    assert "attachments" not in _posts(adapter).patched[-1][1]["props"]
    assert "without its buttons" in caplog.text


async def test_an_update_mattermost_refuses_does_not_raise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    ref = await _post(adapter)
    assert ref is not None
    posts = _posts(adapter)
    posts.patch_error = InvalidOrMissingParameters("400 no")

    with caplog.at_level(logging.WARNING):
        await adapter.update_admin_card(CHANNEL, ref, "Expired", None, None)

    assert posts.patched == []
    assert "stays as it was" in caplog.text


async def test_an_update_whose_post_cannot_be_read_does_not_raise() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    ref = await _post(adapter)
    assert ref is not None
    posts = _posts(adapter)
    posts.read_error = RuntimeError("Mattermost is down")

    await adapter.update_admin_card(CHANNEL, ref, "Expired", None, None)

    assert posts.patched == []

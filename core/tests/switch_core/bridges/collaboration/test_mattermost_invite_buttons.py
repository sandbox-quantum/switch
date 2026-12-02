"""Invite buttons under Switch's own notices on Mattermost: drawn as the Switch
Admin bot with signed contexts, pressed, and taken off once the agent is in.

Mattermost cannot disable a button and hands a post back without its actions'
integrations, so settling a press redraws the buttons left from the post's
props, signed again, and drops the pressed one.
"""

from __future__ import annotations

import copy
import logging
from typing import Any

import pytest
from mattermostdriver.exceptions import InvalidOrMissingParameters

from switch_core.agent_display_name import ZERO_WIDTH_SPACE
from switch_core.bridges.collaboration.mattermost.adapter import MattermostAdapter
from switch_core.bridges.collaboration.mattermost.callback import (
    CardPress,
    read_press,
)
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.invite_offers import INVITE_ACTION, InviteOffer

from .test_mattermost_press import CHANNEL, HANDLE, USER, _adapter, _key, _record
from .test_mattermost_sdk_only import _FakePosts, _posts

HELPER = "6f1c2d3e-0000-4000-8000-000000000001"
REVIEWER = "6f1c2d3e-0000-4000-8000-000000000002"
OFFERS = [
    InviteOffer(agent_id=HELPER, agent_label="Helper", message_id=None),
    InviteOffer(agent_id=REVIEWER, agent_label="Reviewer", message_id=None),
]
NOTICE = "@alice:example.org **Helper** isn't in this room."


def _channel(adapter: MattermostAdapter, kind: str = "O") -> None:
    driver: Any = adapter._admin_driver
    driver.channels.described[CHANNEL] = {"id": CHANNEL, "type": kind}


async def _post(
    adapter: MattermostAdapter, content: str = NOTICE, root: str | None = "root-1"
) -> str | None:
    return await adapter.admin_invite_message(
        CHANNEL, content, root, message_type="absent_agent", offers=OFFERS
    )


def _strip_integrations(posts: _FakePosts, ref: str) -> None:
    """As Mattermost hands a post back to any client, this bridge included."""
    for attachment in posts.stored[ref]["props"].get("attachments") or []:
        for action in attachment.get("actions") or []:
            action.pop("integration", None)


def _press(value: str, ref: str, display: str = "alice") -> InboundInteraction:
    return InboundInteraction(
        channel_id=CHANNEL,
        sender_id=USER,
        sender_name="alice",
        sender_display_name=display,
        action_id=INVITE_ACTION,
        value=value,
        message_ref=ref,
    )


def _body_for(action: dict[str, Any], ref: str) -> dict[str, Any]:
    return {
        "user_id": USER,
        "post_id": ref,
        "channel_id": CHANNEL,
        "context": copy.deepcopy(action["integration"]["context"]),
    }


async def test_the_notice_is_posted_as_the_admin_bot_with_a_button_per_agent() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)

    ref = await _post(adapter)

    posts = _posts(adapter)
    [post] = posts.created
    assert ref == "post-1"
    assert posts.created_by == ["admin-bot"]
    assert post["message"] == "@alice **Helper** isn't in this room."
    assert post["root_id"] == "root-1"
    [attachment] = post["props"]["attachments"]
    buttons = attachment["actions"]
    assert [(b["id"], b["type"], b["name"]) for b in buttons] == [
        ("switchinvite0", "button", "Invite Helper"),
        ("switchinvite1", "button", "Invite Reviewer"),
    ]
    for button, agent_id in zip(buttons, [HELPER, REVIEWER], strict=True):
        assert button["integration"]["url"].endswith("/callback")
        context = button["integration"]["context"]["switch"]
        assert (context["channel"], context["action"], context["value"]) == (
            CHANNEL,
            INVITE_ACTION,
            agent_id,
        )
        assert isinstance(read_press([_key()], _body_for(button, "post-1")), CardPress)
    assert post["props"]["switch_invites"] == [
        {"id": "switchinvite0", "agent_id": HELPER, "name": "Invite Helper"},
        {"id": "switchinvite1", "agent_id": REVIEWER, "name": "Invite Reviewer"},
    ]


async def test_in_a_direct_message_it_goes_out_as_admin_message_would() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter, "D")

    async def agents(channel_id: str) -> list[str]:
        return ["worker"]

    adapter.get_channel_agent_names = agents  # type: ignore[method-assign]

    await _post(adapter, "No agents yet.", None)

    posts = _posts(adapter)
    [post] = posts.created
    assert posts.created_by == ["worker"]
    assert post["message"] == "_Switch:_ No agents yet."
    assert "root_id" not in post
    assert len(post["props"]["attachments"][0]["actions"]) == 2


async def test_without_a_callback_address_the_notice_is_posted_alone() -> None:
    adapter = _adapter(callback_base_url=None)
    _record(adapter)
    _channel(adapter)

    ref = await _post(adapter)

    [post] = _posts(adapter).created
    assert ref == "post-1"
    assert post["message"] == "@alice **Helper** isn't in this room."
    assert post["root_id"] == "root-1"
    assert "props" not in post


async def test_a_notice_longer_than_one_post_is_posted_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    adapter._max_post_size = 4000
    long_notice = "\n".join(["A line of the notice."] * 300)

    with caplog.at_level(logging.WARNING):
        ref = await _post(adapter, long_notice)

    created = _posts(adapter).created
    assert ref == "post-1"
    assert len(created) > 1
    assert all("props" not in post for post in created)
    assert "without its Invite buttons" in caplog.text


async def test_buttons_mattermost_refuses_post_the_notice_alone() -> None:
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

    ref = await _post(adapter)

    assert ref == "post-1"
    assert [("props" in post) for post in tried] == [True, False]
    assert tried[1]["message"] == "@alice **Helper** isn't in this room."
    assert tried[1]["root_id"] == "root-1"


async def test_a_post_whose_outcome_is_unknown_is_not_sent_again() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    posts = _posts(adapter)
    posts.create_error = TimeoutError("response lost")

    assert await _post(adapter) is None
    assert posts.created == []
    assert posts.created_by == ["admin-bot"]


async def test_a_press_reads_back_as_the_invite_action_naming_the_agent() -> None:
    adapter = _adapter()
    seen = _record(adapter)
    _channel(adapter)
    ref = await _post(adapter)
    assert ref is not None
    reviewer = _posts(adapter).created[0]["props"]["attachments"][0]["actions"][1]

    assert await adapter._handle_callback(_body_for(reviewer, ref)) == {}

    assert seen == [
        InboundInteraction(
            channel_id=CHANNEL,
            sender_id=USER,
            sender_name=HANDLE,
            sender_display_name=HANDLE,
            action_id=INVITE_ACTION,
            value=REVIEWER,
            message_ref=ref,
        )
    ]


async def test_settling_takes_off_only_the_pressed_button_and_says_the_line() -> None:
    adapter = _adapter()
    seen = _record(adapter)
    _channel(adapter)
    ref = await _post(adapter)
    assert ref is not None
    posts = _posts(adapter)
    _strip_integrations(posts, ref)

    await adapter.settle_invite_press(_press(HELPER, ref), "✅ @alice added Helper")

    patched_ref, patch = posts.patched[-1]
    assert patched_ref == ref
    assert set(patch) == {"props"}
    props = patch["props"]
    assert props["from_bot"] == "true"
    [attachment] = props["attachments"]
    assert attachment["footer"] == f"✅ @{ZERO_WIDTH_SPACE}alice added Helper"
    [left] = attachment["actions"]
    assert (left["id"], left["name"]) == ("switchinvite1", "Invite Reviewer")
    assert props["switch_invites"] == [
        {"id": "switchinvite1", "agent_id": REVIEWER, "name": "Invite Reviewer"}
    ]
    # The button left is signed again, so it still presses.
    await adapter._handle_callback(_body_for(left, ref))
    assert [(press.action_id, press.value) for press in seen] == [
        (INVITE_ACTION, REVIEWER)
    ]


async def test_each_settle_adds_its_line_and_the_last_takes_the_buttons() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    ref = await _post(adapter)
    assert ref is not None
    posts = _posts(adapter)

    _strip_integrations(posts, ref)
    await adapter.settle_invite_press(_press(HELPER, ref), "✅ Alice added Helper")
    _strip_integrations(posts, ref)
    await adapter.settle_invite_press(_press(REVIEWER, ref), "✅ Bob added Reviewer")

    props = posts.stored[ref]["props"]
    assert props["attachments"] == [
        {"footer": "✅ Alice added Helper · ✅ Bob added Reviewer"}
    ]
    assert props["switch_invites"] == []


async def test_with_no_callback_address_left_settling_takes_every_button() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    ref = await _post(adapter)
    assert ref is not None
    adapter._on_interaction = None

    await adapter.settle_invite_press(_press(HELPER, ref), "✅ Alice added Helper")

    assert _posts(adapter).patched[-1][1]["props"]["attachments"] == [
        {"footer": "✅ Alice added Helper"}
    ]


async def test_a_settle_mattermost_refuses_does_not_raise(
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
        await adapter.settle_invite_press(_press(HELPER, ref), "✅ Alice added Helper")

    assert posts.patched == []
    assert "stays pressable" in caplog.text


async def test_a_settle_whose_post_cannot_be_read_does_not_raise() -> None:
    adapter = _adapter()
    _record(adapter)
    _channel(adapter)
    ref = await _post(adapter)
    assert ref is not None
    posts = _posts(adapter)
    posts.read_error = RuntimeError("Mattermost is down")

    await adapter.settle_invite_press(_press(HELPER, ref), "✅ Alice added Helper")

    assert posts.patched == []

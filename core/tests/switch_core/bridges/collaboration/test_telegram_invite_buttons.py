"""Invite buttons under Switch's own notices on Telegram: drawn on the bot's
post, pressed, and taken off once the agent is in."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from telegram import (
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
)
from telegram.error import BadRequest, TimedOut

from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.telegram.adapter import (
    _MAX_CALLBACK_BYTES,
    TelegramAdapter,
)
from switch_core.bridges.collaboration.telegram.chunking import MAX_MESSAGE
from switch_core.invite_offers import INVITE_ACTION, InviteOffer

from .test_telegram_adapter import (
    CHAT_ID,
    _adapter,
    _bot,
    _FakeCallbackQuery,
    _FakeChat,
    _FakeSentMessage,
    _FakeUpdate,
    _FakeUser,
)

CHANNEL = str(CHAT_ID)
HELPER = "00000000-0000-4000-8000-000000000001"
REVIEWER = "00000000-0000-4000-8000-000000000002"
OFFERS = [
    InviteOffer(agent_id=HELPER, agent_label="Helper", message_id=None),
    InviteOffer(agent_id=REVIEWER, agent_label="Reviewer", message_id=None),
]


async def _ignore(_interaction: InboundInteraction) -> None:
    return None


def _listening() -> TelegramAdapter:
    adapter = _adapter()
    adapter.set_interaction_handler(_ignore)
    return adapter


def _keyboard(message: dict[str, Any]) -> list[list[tuple[str, str | None]]]:
    markup = message.get("reply_markup")
    if markup is None:
        return []
    return [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard]


async def test_the_notice_is_posted_as_admin_message_posts_it_with_a_button_per_agent() -> (
    None
):
    adapter = _listening()
    plain = _listening()
    content = "⚠️ **Helper** isn't in this room."

    ref = await adapter.admin_invite_message(
        CHANNEL, content, f"{CHAT_ID}:5", message_type="absent_agent", offers=OFFERS
    )
    await plain.admin_message(CHANNEL, content, f"{CHAT_ID}:5")

    assert ref == f"{CHAT_ID}:501"
    [sent] = _bot(adapter).messages
    [notice] = _bot(plain).messages
    # Unattributed, rendered and anchored exactly as the plain notice is.
    assert sent["text"] == notice["text"] == "⚠️ <b>Helper</b> isn't in this room."
    assert sent["parse_mode"] == "HTML"
    assert sent["reply_parameters"].message_id == 5
    assert sent["reply_parameters"] == notice["reply_parameters"]
    assert _keyboard(sent) == [
        [("Invite Helper", f"si:{HELPER}")],
        [("Invite Reviewer", f"si:{REVIEWER}")],
    ]
    assert all(
        len(b.callback_data.encode()) <= _MAX_CALLBACK_BYTES
        for row in sent["reply_markup"].inline_keyboard
        for b in row
    )


async def test_no_buttons_are_drawn_where_no_press_would_be_heard() -> None:
    adapter = _adapter()

    ref = await adapter.admin_invite_message(
        CHANNEL, "No agents yet.", None, message_type="no_agents", offers=OFFERS
    )

    assert ref == f"{CHAT_ID}:501"
    [sent] = _bot(adapter).messages
    assert sent["text"] == "No agents yet."
    assert "reply_markup" not in sent


async def test_a_notice_without_room_for_its_settled_lines_is_posted_alone() -> None:
    adapter = _listening()
    content = "x" * (MAX_MESSAGE - 50)

    await adapter.admin_invite_message(
        CHANNEL, content, None, message_type="no_agents", offers=OFFERS
    )

    [sent] = _bot(adapter).messages
    assert sent["text"] == content
    assert "reply_markup" not in sent


async def test_a_notice_telegram_refuses_is_posted_alone() -> None:
    adapter = _listening()
    _bot(adapter).send_message_error = BadRequest("Button_data_invalid")

    ref = await adapter.admin_invite_message(
        CHANNEL, "No agents yet.", None, message_type="no_agents", offers=OFFERS
    )

    assert ref == f"{CHAT_ID}:501"
    [sent] = _bot(adapter).messages
    assert sent["text"] == "No agents yet."
    assert "reply_markup" not in sent


async def test_a_post_that_may_have_landed_is_not_posted_again() -> None:
    adapter = _listening()
    _bot(adapter).send_message_error = TimedOut()

    ref = await adapter.admin_invite_message(
        CHANNEL, "No agents yet.", None, message_type="no_agents", offers=OFFERS
    )

    assert ref is None
    assert _bot(adapter).messages == []


async def _press(
    adapter: TelegramAdapter, data: str, message: Any, line: str | None
) -> list[InboundInteraction]:
    seen: list[InboundInteraction] = []

    async def on_press(interaction: InboundInteraction) -> None:
        seen.append(interaction)
        if line is not None:
            await adapter.settle_invite_press(interaction, line)

    adapter.set_interaction_handler(on_press)
    await adapter._handle_update(
        _FakeUpdate(
            callback_query=_FakeCallbackQuery(
                data=data, message=message, from_user=_FakeUser(user_id=9)
            )
        )
    )
    return seen


async def test_a_press_reads_back_as_the_invite_action_on_the_posted_notice() -> None:
    adapter = _listening()
    ref = await adapter.admin_invite_message(
        CHANNEL, "No agents yet.", None, message_type="no_agents", offers=OFFERS
    )
    assert ref is not None
    chat_id, message_id = ref.split(":")
    [_, [(_, data)]] = _keyboard(_bot(adapter).messages[0])
    assert data is not None

    seen = await _press(
        adapter,
        data,
        _FakeSentMessage(_FakeChat(int(chat_id)), int(message_id)),
        line=None,
    )

    assert seen == [
        InboundInteraction(
            channel_id=CHANNEL,
            sender_id="9",
            sender_name="alice",
            sender_display_name="Alice",
            action_id=INVITE_ACTION,
            value=REVIEWER,
            message_ref=ref,
        )
    ]
    assert _bot(adapter).answers == [
        {"callback_query_id": "cq-1", "text": None, "show_alert": False}
    ]


@pytest.mark.parametrize("data", ["si:", "si", "sI:x"])
async def test_a_malformed_invite_press_is_not_ours(data: str) -> None:
    adapter = _listening()

    seen = await _press(adapter, data, _FakeSentMessage(_FakeChat(), 501), line=None)

    assert seen == []
    assert _bot(adapter).answers == [
        {"callback_query_id": "cq-1", "text": None, "show_alert": False}
    ]


def _notice(*offers: InviteOffer) -> Message:
    """The notice as Telegram hands it back with a press: its text as entities,
    and the keyboard it shows now."""
    return Message(
        message_id=501,
        date=datetime.now(UTC),
        chat=Chat(id=CHAT_ID, type=Chat.SUPERGROUP),
        text="Helper is not in this room.",
        entities=(MessageEntity(type=MessageEntity.BOLD, offset=0, length=6),),
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        text=o.button_label, callback_data=f"si:{o.agent_id}"
                    )
                ]
                for o in offers
            ]
        ),
    )


async def test_a_settled_press_takes_only_its_own_button_and_says_the_line() -> None:
    adapter = _listening()

    await _press(
        adapter, f"si:{HELPER}", _notice(*OFFERS), line="✅ A<b>&c added Helper"
    )

    [edit] = _bot(adapter).edits
    assert edit["chat_id"] == CHAT_ID and edit["message_id"] == 501
    assert edit["parse_mode"] == "HTML"
    assert edit["text"] == (
        "<b>Helper</b> is not in this room.\n✅ A&lt;b&gt;&amp;c added Helper"
    )
    assert _keyboard(edit) == [[("Invite Reviewer", f"si:{REVIEWER}")]]
    assert _bot(adapter).answers == [
        {"callback_query_id": "cq-1", "text": None, "show_alert": False}
    ]


async def test_the_last_button_settled_takes_the_keyboard_with_it() -> None:
    adapter = _listening()

    await _press(
        adapter, f"si:{HELPER}", _notice(OFFERS[0]), line="✅ Alice added Helper"
    )

    [edit] = _bot(adapter).edits
    assert edit["reply_markup"] is None
    assert edit["text"].endswith("\n✅ Alice added Helper")


async def test_a_settle_telegram_refuses_does_not_raise() -> None:
    adapter = _listening()
    _bot(adapter).edit_error = BadRequest("Message to edit not found")

    await _press(
        adapter, f"si:{HELPER}", _notice(*OFFERS), line="✅ Alice added Helper"
    )

    assert _bot(adapter).edits == []
    assert _bot(adapter).answers == [
        {"callback_query_id": "cq-1", "text": None, "show_alert": False}
    ]


async def test_a_settle_with_no_press_to_edit_does_not_raise() -> None:
    adapter = _listening()

    await adapter.settle_invite_press(
        InboundInteraction(
            channel_id=CHANNEL,
            sender_id="9",
            sender_name="alice",
            sender_display_name="Alice",
            action_id=INVITE_ACTION,
            value=HELPER,
            message_ref=f"{CHAT_ID}:501",
        ),
        "✅ Alice added Helper",
    )

    assert _bot(adapter).edits == []

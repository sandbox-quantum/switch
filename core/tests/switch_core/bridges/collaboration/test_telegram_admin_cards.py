"""Switch's own notices with buttons under them (`admin_card`) on Telegram:
posted as the bot, each button pressed by its id and value, and redrawn from
the room's copy of the notice."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from telegram.error import BadRequest, ChatMigrated, Forbidden, TimedOut

from switch_core.bridges.agent.agent_change_requests import again_card, notice_card
from switch_core.bridges.collaboration.models import InboundInteraction
from switch_core.bridges.collaboration.telegram.adapter import (
    _MAX_CALLBACK_BYTES,
    TelegramAdapter,
    _press_action,
)
from switch_core.bridges.collaboration.telegram.chunking import MAX_MESSAGE
from switch_core.ui_spec import UISpec, parse_ui_spec, pressed_button

from .test_telegram_adapter import (
    CHAT_ID,
    SCOUT_MARK,
    _adapter,
    _bot,
    _FakeChat,
    _FakeSentMessage,
    _FakeUser,
)
from .test_telegram_sdk_only import _press

CHANNEL = str(CHAT_ID)
NOTICE = parse_ui_spec(notice_card("n-1"))
NOTICE_TEXT = "**helper** wants to change **builder**\n\nOnly ada can approve"
TYPED = "ada can reply `!agent-change builder confirm` or `… drop` within 10 minutes."
EXPIRES = datetime(2027, 1, 15, 8, 0, tzinfo=UTC)
EXPIRY_MARK = " · expires at 08:00 UTC"


def _handled(adapter: TelegramAdapter) -> list[InboundInteraction]:
    seen: list[InboundInteraction] = []

    async def record(interaction: InboundInteraction) -> None:
        seen.append(interaction)

    adapter.set_interaction_handler(record)
    return seen


def _spec(buttons: dict[str, tuple[str, dict[str, Any]]]) -> UISpec:
    """A card of one row of `buttons`, each keyed to its (type, props)."""
    return parse_ui_spec(
        {
            "root": "card",
            "elements": {
                "card": {"type": "Card", "props": {}, "children": ["acts"]},
                "acts": {"type": "Actions", "props": {}, "children": list(buttons)},
                **{
                    key: {"type": kind, "props": props, "children": []}
                    for key, (kind, props) in buttons.items()
                },
            },
        }
    )


async def _notice(
    adapter: TelegramAdapter,
    spec: UISpec = NOTICE,
    *,
    content: str = NOTICE_TEXT,
    thread_root_id: str | None = None,
) -> str | None:
    return await adapter.admin_card(
        CHANNEL, content, spec, thread_root_id, fallback=TYPED, expires_at=EXPIRES
    )


def _keyboard(message: dict[str, Any]) -> list[list[Any]]:
    markup = message["reply_markup"]
    return [] if markup is None else [list(row) for row in markup.inline_keyboard]


def _press_on(ref: str) -> dict[str, Any]:
    chat_id, message_id = ref.split(":")
    return {
        "message": _FakeSentMessage(_FakeChat(int(chat_id)), int(message_id)),
        "from_user": _FakeUser(user_id=9, username="ada"),
    }


# ── Posting ──────────────────────────────────────────────────────────────────


async def test_a_notice_with_buttons_is_the_bots_own_message() -> None:
    """Unattributed and rendered as `admin_message` renders it, with when it
    expires, and no command to type."""
    adapter = _adapter()
    _handled(adapter)
    plain = _adapter()
    await plain.admin_message(CHANNEL, NOTICE_TEXT)

    ref = await _notice(adapter)

    [sent] = _bot(adapter).messages
    assert ref == f"{CHAT_ID}:501"
    assert sent["parse_mode"] == "HTML"
    assert sent["text"] == _bot(plain).messages[0]["text"] + EXPIRY_MARK
    assert sent["text"].startswith("<b>helper</b> wants to change <b>builder</b>")
    assert SCOUT_MARK not in sent["text"] and "(AI agent)" not in sent["text"]
    assert "!agent-change" not in sent["text"]
    [row] = _keyboard(sent)
    assert [(b.text, b.callback_data, b.url) for b in row] == [
        ("Approve", "sa:confirm n-1", None),
        ("Drop", "sa:drop n-1", None),
    ]
    assert [b.api_kwargs.get("style") for b in row] == ["primary", "danger"]


async def test_a_notice_with_no_expiry_says_none() -> None:
    adapter = _adapter()
    _handled(adapter)

    await adapter.admin_card(
        CHANNEL, NOTICE_TEXT, NOTICE, None, fallback=TYPED, expires_at=None
    )

    assert "expires" not in _bot(adapter).messages[0]["text"]


async def test_a_notice_is_anchored_where_admin_message_anchors_it() -> None:
    adapter = _adapter()
    _handled(adapter)
    plain = _adapter()
    await plain.admin_message(CHANNEL, NOTICE_TEXT, f"{CHAT_ID}:88")

    await _notice(adapter, thread_root_id=f"{CHAT_ID}:88")

    [sent] = _bot(adapter).messages
    [typed] = _bot(plain).messages
    anchors = [
        (
            m["reply_parameters"].message_id,
            m["reply_parameters"].allow_sending_without_reply,
        )
        for m in (sent, typed)
    ]
    assert anchors == [(88, True), (88, True)]


async def test_link_buttons_are_links_and_long_labels_are_cut() -> None:
    adapter = _adapter()
    _handled(adapter)
    spec = _spec(
        {
            "go": ("Button", {"id": "go", "label": "G" * 75}),
            "docs": (
                "LinkButton",
                {"label": "Docs", "url": "https://example.com/docs"},
            ),
        }
    )

    await _notice(adapter, spec)

    [row] = _keyboard(_bot(adapter).messages[0])
    assert [(b.text, b.callback_data, b.url) for b in row] == [
        ("G" * 47 + "…", "sa:go go", None),
        ("Docs", None, "https://example.com/docs"),
    ]


async def test_a_button_whose_press_does_not_fit_posts_the_typed_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    _handled(adapter)
    spec = _spec(
        {
            "ok": ("Button", {"id": "ok", "label": "OK", "value": "v"}),
            "big": ("Button", {"id": "big", "label": "Big", "value": "v" * 58}),
        }
    )
    assert len("sa:big " + "v" * 58) > _MAX_CALLBACK_BYTES

    with caplog.at_level(logging.WARNING):
        ref = await _notice(adapter, spec)

    [sent] = _bot(adapter).messages
    assert ref == f"{CHAT_ID}:501"
    assert sent["text"] == adapter.translate_outbound(TYPED)
    assert "reply_markup" not in sent
    assert "'big' button" in caplog.text


async def test_a_press_at_the_limit_still_draws() -> None:
    adapter = _adapter()
    _handled(adapter)
    value = "v" * (_MAX_CALLBACK_BYTES - len("sa:big "))
    spec = _spec({"big": ("Button", {"id": "big", "label": "B", "value": value})})

    await _notice(adapter, spec)

    [[button]] = _keyboard(_bot(adapter).messages[0])
    assert len(button.callback_data.encode()) == _MAX_CALLBACK_BYTES


async def test_a_notice_where_presses_go_nowhere_is_its_typed_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()

    with caplog.at_level(logging.WARNING):
        await _notice(adapter)

    [sent] = _bot(adapter).messages
    assert sent["text"] == adapter.translate_outbound(TYPED)
    assert "reply_markup" not in sent
    assert "handles no presses" in caplog.text


async def test_buttons_are_drawn_only_where_a_press_is_heard() -> None:
    adapter = _adapter()
    assert adapter.draws_admin_cards() is False

    _handled(adapter)

    assert adapter.draws_admin_cards() is True


async def test_a_notice_too_long_for_one_message_is_its_typed_text() -> None:
    adapter = _adapter()
    _handled(adapter)

    await _notice(adapter, content="x" * MAX_MESSAGE)

    [sent] = _bot(adapter).messages
    assert sent["text"] == adapter.translate_outbound(TYPED)


@pytest.mark.parametrize(
    "refusal",
    [
        BadRequest("can't parse entities"),
        Forbidden("bot was kicked"),
        ChatMigrated(-1009876543210),
    ],
)
async def test_a_notice_telegram_refuses_is_posted_as_its_typed_text(
    refusal: Exception,
) -> None:
    adapter = _adapter()
    _handled(adapter)
    _bot(adapter).send_message_error = refusal

    ref = await _notice(adapter)

    [sent] = _bot(adapter).messages
    assert ref == f"{CHAT_ID}:501"
    assert sent["text"] == adapter.translate_outbound(TYPED)
    assert "reply_markup" not in sent


async def test_a_notice_that_may_have_landed_is_not_posted_twice() -> None:
    adapter = _adapter()
    _handled(adapter)
    _bot(adapter).send_message_error = TimedOut()

    ref = await _notice(adapter)

    assert ref is None
    assert _bot(adapter).messages == []


# ── Pressing ─────────────────────────────────────────────────────────────────


async def test_a_press_names_its_button_and_the_notice_it_is_on() -> None:
    adapter = _adapter()
    _handled(adapter)
    ref = await _notice(adapter)
    assert ref is not None

    seen = await _press(adapter, "sa:approve n-1", **_press_on(ref))

    assert seen == [
        InboundInteraction(
            channel_id=CHANNEL,
            sender_id="9",
            sender_name="ada",
            sender_display_name="Alice",
            action_id="switch.ui:approve",
            value="n-1",
            message_ref=ref,
        )
    ]
    assert _bot(adapter).answers == [
        {"callback_query_id": "cq-1", "text": None, "show_alert": False}
    ]


async def test_every_button_drawn_on_the_agent_change_notice_resolves() -> None:
    """Core matches a press against the card the notice's room message draws,
    by the button's action and value."""
    spec = parse_ui_spec(notice_card("nonce-1"))
    adapter = _adapter()
    _handled(adapter)
    ref = await _notice(adapter, spec)
    assert ref is not None
    [row] = _keyboard(_bot(adapter).messages[0])
    assert len(row) == 2

    for drawn in row:
        [press] = await _press(adapter, drawn.callback_data, **_press_on(ref))
        button = pressed_button(spec, press.action_id, press.value)
        assert button is not None and button.label == drawn.text


@pytest.mark.parametrize(
    ("data", "pressed"),
    [
        ("sa:approve n-1", ("switch.ui:approve", "n-1")),
        ("sa:a.b:c-d v w", ("switch.ui:a.b:c-d", "v w")),
        ("sa:approve", None),
        ("sa:approve ", None),
        ("sa: n-1", None),
        ("sa:", None),
        ("sa", None),
        ("sax:approve n-1", None),
        ("xsa:approve n-1", None),
        ("SA:approve n-1", None),
    ],
)
def test_a_notice_press_is_read_as_strictly_as_it_is_written(
    data: str, pressed: tuple[str, str] | None
) -> None:
    assert _press_action(data) == pressed


async def test_a_malformed_notice_press_reaches_nobody_but_is_closed() -> None:
    adapter = _adapter()

    seen = await _press(adapter, "sa:approve", **_press_on(f"{CHAT_ID}:501"))

    assert seen == []
    assert _bot(adapter).answers == [
        {"callback_query_id": "cq-1", "text": None, "show_alert": False}
    ]


# ── Redrawing ────────────────────────────────────────────────────────────────


async def test_updating_a_notice_draws_the_buttons_of_its_new_state() -> None:
    """From the arguments alone, on an adapter that never posted it."""
    poster = _adapter()
    _handled(poster)
    ref = await _notice(poster)
    assert ref is not None
    adapter = _adapter()

    await adapter.update_admin_card(
        CHANNEL, ref, "**Expired**", parse_ui_spec(again_card("n-1")), None
    )
    await adapter.update_admin_card(CHANNEL, ref, "Waiting", NOTICE, EXPIRES)

    expired, waiting = _bot(adapter).edits
    assert expired["chat_id"] == CHAT_ID and expired["message_id"] == 501
    assert expired["parse_mode"] == "HTML"
    assert expired["text"] == "<b>Expired</b>"
    assert [[(b.text, b.callback_data) for b in r] for r in _keyboard(expired)] == [
        [("Ask again", "sa:again n-1")]
    ]
    assert waiting["text"] == "Waiting" + EXPIRY_MARK
    assert [[b.callback_data for b in r] for r in _keyboard(waiting)] == [
        ["sa:confirm n-1", "sa:drop n-1"]
    ]


async def test_updating_a_notice_to_how_it_ended_takes_its_buttons_off() -> None:
    adapter = _adapter()

    await adapter.update_admin_card(
        CHANNEL, f"{CHAT_ID}:501", "asks\n\n✅ Approved by **ada**", None, None
    )

    [edit] = _bot(adapter).edits
    assert edit["reply_markup"] is None
    assert edit["text"] == adapter.translate_outbound("asks\n\n✅ Approved by **ada**")


@pytest.mark.parametrize(
    "refusal",
    [BadRequest("message to edit not found"), Forbidden("bot was kicked"), TimedOut()],
)
async def test_an_update_telegram_refuses_does_not_raise(
    refusal: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = _adapter()
    _bot(adapter).edit_error = refusal

    with caplog.at_level(logging.WARNING):
        await adapter.update_admin_card(CHANNEL, f"{CHAT_ID}:501", "Done", None, None)

    assert _bot(adapter).edits == []
    assert "stays as it was" in caplog.text


async def test_an_update_to_what_the_notice_already_shows_is_quiet(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    _bot(adapter).edit_error = BadRequest("Message is not modified")

    with caplog.at_level(logging.WARNING):
        await adapter.update_admin_card(CHANNEL, f"{CHAT_ID}:501", "Done", None, None)

    assert "stays as it was" not in caplog.text


@pytest.mark.parametrize(
    ("ref", "content", "spec", "reason"),
    [
        ("not-a-ref", "Done", None, "names no message"),
        (f"{CHAT_ID}:501", "x" * (MAX_MESSAGE + 1), None, "characters"),
        (
            f"{CHAT_ID}:501",
            "Done",
            _spec({"big": ("Button", {"id": "big", "label": "B", "value": "v" * 60})}),
            "'big' button",
        ),
    ],
)
async def test_an_update_that_cannot_be_drawn_leaves_the_notice(
    ref: str,
    content: str,
    spec: UISpec | None,
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()

    with caplog.at_level(logging.WARNING):
        await adapter.update_admin_card(CHANNEL, ref, content, spec, None)

    assert _bot(adapter).edits == []
    assert reason in caplog.text and "stays as it was" in caplog.text


async def test_an_update_with_no_bot_connected_does_not_raise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = _adapter()
    adapter._bot = None

    with caplog.at_level(logging.WARNING):
        await adapter.update_admin_card(CHANNEL, f"{CHAT_ID}:501", "Done", None, None)

    assert "stays as it was" in caplog.text

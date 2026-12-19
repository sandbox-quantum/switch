"""Who renders an admin/system message on its way out of Matrix.

`admin_message` takes Switch Markdown and renders it itself, because most of
its callers are notices composed in `collaboration_core` with no adapter in reach. The
relay path here has to respect that and pass the body unrendered.

It did not, and the two halves each did the conversion: a `!list-agents` reply
reached Telegram reading `&lt;b&gt;Agents in this room:&lt;/b&gt;`, because the
second pass escaped the markup the first one had produced. Nothing covered the
relay path at the time, so nothing caught it.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.agent_secrets.forms import answer_card
from switch_core.agent_secrets.requests import (
    answer_text,
    answered_text,
    requested_text,
    with_answer_button,
)
from switch_core.bridges.agent.agent_change_requests import again_card, notice_card
from switch_core.bridges.collaboration.collaboration_core import (
    ADMIN_MARKER,
    CollaborationCore,
)
from switch_core.clients.admin_messages import (
    AGENT_CHANGE_KEY,
    AGENT_CHANGE_SETTLED_KEY,
    SECRET_REQUEST_FOR_KEY,
    SECRET_REQUEST_KEY,
    SECRET_REQUEST_STATE_KEY,
)
from switch_core.transport import InboundMessage, RoomRef
from switch_core.ui_spec import UI_CONTENT_KEY, UISpec, parse_ui_spec
from tests.switch_core.bridges.collaboration.outbound_fakes import (
    posting_without_a_database,
)

BODY = "**Agents in this room:**\n- **scout** — Claude Code"


class _RecordingAdapter:
    """Records what each send path was handed, and renders like a real adapter.

    `translate_outbound` escapes first, exactly as the HTML-producing adapters
    do, so a body run through it twice comes back with visible entities — which
    is what makes the double conversion detectable here rather than merely
    counted.
    """

    def __init__(self) -> None:
        self.admin_calls: list[str] = []
        self.message_calls: list[str] = []
        self.card_calls: list[tuple[str, UISpec]] = []
        self.settled: list[tuple[str, str]] = []
        self.draws_cards = False
        self.opens_forms = False
        self.edits_messages = True

    def translate_outbound(self, content: str) -> str:
        escaped = (
            content.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )
        out, parts = "", escaped.split("**")
        for index, part in enumerate(parts):
            out += part if index % 2 == 0 else f"<b>{part}</b>"
        return out

    async def admin_message(
        self,
        channel_id: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        message_type: str | None = None,
    ) -> str | None:
        self.admin_calls.append(content)
        return "ref-admin"

    async def admin_card(
        self,
        channel_id: str,
        content: str,
        spec: UISpec,
        thread_root_id: str | None,
        *,
        fallback: str,
        expires_at: datetime | None,
    ) -> str | None:
        self.card_calls.append((content, spec, fallback, expires_at))
        return "ref-card"

    async def update_admin_card(
        self,
        channel_id: str,
        message_ref: str,
        content: str,
        spec: UISpec | None,
        expires_at: datetime | None,
    ) -> None:
        self.settled.append((message_ref, content, spec, expires_at))

    def draws_admin_cards(self) -> bool:
        return self.draws_cards

    def opens_secret_forms(self) -> bool:
        return self.opens_forms

    async def send_message(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        room_wide_mention: bool = False,
    ) -> str | None:
        self.message_calls.append(content)
        return "ref-msg"


def _bridge(adapter: _RecordingAdapter) -> CollaborationCore:
    core = object.__new__(CollaborationCore)
    core._bridge_type = "slack"  # type: ignore[attr-defined]
    core._bridge_id = "bridge-1"  # type: ignore[attr-defined]
    core._bridge_display_name = "Test workspace"  # type: ignore[attr-defined]
    core._adapter = adapter  # type: ignore[assignment]
    core._human_user_ids = set()  # type: ignore[assignment]
    core._workspace_consumer_transport_user_id = "@bridge:switch.local"  # type: ignore[assignment]
    core._find_channel = lambda **_kwargs: "C1"  # type: ignore[assignment]
    core._channel_to_room = {"C1": ("room-uuid", "!r:switch.local")}  # type: ignore[assignment]
    core._room_tenant = _tenant  # type: ignore[assignment]
    posting_without_a_database(core)
    core._outbound_thread_root_ref = _none  # type: ignore[assignment]
    return core


async def _none(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _tenant(*_args: Any, **_kwargs: Any) -> str:
    return "tenant-1"


def _event(*, admin: bool) -> InboundMessage:
    content: dict[str, Any] = {}
    if admin:
        content[ADMIN_MARKER] = {"type": "command_result"}
    return InboundMessage(
        room_id="!r:switch.local",
        event_id="$e1",
        sender="@someone:switch.local",
        timestamp=1700000000000,
        content=content,
        body=BODY,
        sender_name=None if admin else "scout",
    )


async def test_an_admin_event_reaches_the_adapter_unrendered() -> None:
    adapter = _RecordingAdapter()

    await _bridge(adapter).handle_outbound_message(
        RoomRef("!r:switch.local"), _event(admin=True)
    )

    # Handed on as written, for admin_message to render once.
    assert adapter.admin_calls == [BODY]
    assert adapter.message_calls == []


async def test_an_agent_message_is_still_rendered_by_the_relay() -> None:
    # The other half of the contract, and the reason this is not simply
    # "never render in the relay": send_message takes rendered content.
    adapter = _RecordingAdapter()

    await _bridge(adapter).handle_outbound_message(
        RoomRef("!r:switch.local"), _event(admin=False)
    )

    assert adapter.admin_calls == []
    assert adapter.message_calls == [
        "<b>Agents in this room:</b>\n- <b>scout</b> — Claude Code"
    ]


NOTICE_BODY = "🛠️ **helper** wants to change **builder**\n\n- bypass mode on"
NOTICE_TEXT = f"{NOTICE_BODY}\n\nOnly ada can approve"
EXPIRES = datetime(2027, 1, 15, 8, 0, tzinfo=UTC)


def _notice_content(*, admin: bool = True, nonce: str = "n-1") -> dict[str, Any]:
    content: dict[str, Any] = {
        UI_CONTENT_KEY: notice_card(nonce),
        AGENT_CHANGE_KEY: {
            "agent": "builder",
            "nonce": nonce,
            "owner_id": "user-ada",
            "owner": "ada",
            "text": NOTICE_TEXT,
            "expires_at": int(EXPIRES.timestamp()),
        },
    }
    if admin:
        content[ADMIN_MARKER] = {"type": "agent_lifecycle"}
    return content


def _with_notice(core: CollaborationCore, notice: Any) -> CollaborationCore:
    """`core` reading `notice` as the room's `$notice`, posted as `C1:9.0`."""

    @contextlib.asynccontextmanager
    async def session() -> AsyncIterator[Any]:
        yield None

    async def by_event(_session: Any, event_id: str) -> Any:
        return notice if event_id == "$notice" else None

    async def post_for(event_id: str) -> str | None:
        return "C1:9.0" if event_id == "$notice" else None

    core._session_factory = session  # type: ignore[assignment]
    core._message_store = SimpleNamespace(get_by_transport_event_id=by_event)  # type: ignore[assignment]
    core._external_post_for_event = post_for  # type: ignore[method-assign]
    return core


def _answer(**settled: Any) -> InboundMessage:
    return InboundMessage(
        room_id="!r:switch.local",
        event_id="$answer",
        sender="@admin:switch.local",
        timestamp=1700000000000,
        content={
            ADMIN_MARKER: {"type": "command_result"},
            AGENT_CHANGE_SETTLED_KEY: {
                "notice_event_id": "$notice",
                "agent": "builder",
                "nonce": "n-1",
                "state": "approved",
                "text": "✅ Approved by ada",
                **settled,
            },
        },
        body="Changed `builder`, as helper asked",
        sender_name=None,
    )


async def test_an_admin_notice_with_buttons_goes_to_admin_card() -> None:
    adapter = _RecordingAdapter()
    adapter.draws_cards = True
    event = _event(admin=True)
    event.content.update(_notice_content())

    await _bridge(adapter).handle_outbound_message(RoomRef("!r:switch.local"), event)

    assert adapter.card_calls == [
        (NOTICE_TEXT, parse_ui_spec(notice_card("n-1")), BODY, EXPIRES)
    ]
    assert adapter.admin_calls == []


async def test_a_platform_that_draws_no_buttons_posts_the_notice_as_its_text() -> None:
    """What `admin_card` would post there anyway, without it saying each
    time that the buttons could not be drawn."""
    adapter = _RecordingAdapter()
    event = _event(admin=True)
    event.content.update(_notice_content())

    await _bridge(adapter).handle_outbound_message(RoomRef("!r:switch.local"), event)

    assert adapter.card_calls == []
    assert adapter.admin_calls == [BODY]


async def test_a_notice_whose_card_text_is_missing_is_posted_as_its_text() -> None:
    adapter = _RecordingAdapter()
    event = _event(admin=True)
    event.content.update(_notice_content())
    del event.content[AGENT_CHANGE_KEY]["text"]

    await _bridge(adapter).handle_outbound_message(RoomRef("!r:switch.local"), event)

    assert adapter.card_calls == []
    assert adapter.admin_calls == [BODY]


async def test_an_answer_settles_its_notice() -> None:
    adapter = _RecordingAdapter()
    notice = SimpleNamespace(
        room_id="room-uuid", body=NOTICE_BODY, content=_notice_content()
    )
    core = _with_notice(_bridge(adapter), notice)

    await core.handle_outbound_message(RoomRef("!r:switch.local"), _answer())

    assert adapter.admin_calls == ["Changed `builder`, as helper asked"]
    assert adapter.settled == [("C1:9.0", "✅ Approved by ada", None, None)]


async def test_an_expiry_puts_ask_again_on_its_notice() -> None:
    adapter = _RecordingAdapter()
    notice = SimpleNamespace(
        room_id="room-uuid", body=NOTICE_BODY, content=_notice_content()
    )
    core = _with_notice(_bridge(adapter), notice)

    await core.handle_outbound_message(
        RoomRef("!r:switch.local"), _answer(state="expired", text="⌛ Expired")
    )

    assert adapter.settled == [
        ("C1:9.0", "⌛ Expired", parse_ui_spec(again_card("n-1")), None)
    ]


async def test_a_reopened_request_puts_approve_and_drop_back_with_its_expiry() -> None:
    adapter = _RecordingAdapter()
    notice = SimpleNamespace(
        room_id="room-uuid", body=NOTICE_BODY, content=_notice_content()
    )
    core = _with_notice(_bridge(adapter), notice)
    later = EXPIRES + timedelta(minutes=30)

    await core.handle_outbound_message(
        RoomRef("!r:switch.local"),
        _answer(state="waiting", text=NOTICE_TEXT, expires_at=int(later.timestamp())),
    )

    assert adapter.settled == [
        ("C1:9.0", NOTICE_TEXT, parse_ui_spec(notice_card("n-1")), later)
    ]


async def test_a_reopened_request_with_no_expiry_updates_nothing() -> None:
    adapter = _RecordingAdapter()
    notice = SimpleNamespace(
        room_id="room-uuid", body=NOTICE_BODY, content=_notice_content()
    )
    core = _with_notice(_bridge(adapter), notice)

    await core.handle_outbound_message(
        RoomRef("!r:switch.local"), _answer(state="waiting", text=NOTICE_TEXT)
    )

    assert adapter.settled == []


@pytest.mark.parametrize(
    ("notice", "settled"),
    [
        # The answer is to a newer request than the notice.
        (
            SimpleNamespace(
                room_id="room-uuid", body=NOTICE_BODY, content=_notice_content()
            ),
            {"nonce": "n-2"},
        ),
        # Not a notice Switch posted.
        (
            SimpleNamespace(
                room_id="room-uuid",
                body=NOTICE_BODY,
                content=_notice_content(admin=False),
            ),
            {},
        ),
        # A notice in another room.
        (
            SimpleNamespace(
                room_id="room-other", body=NOTICE_BODY, content=_notice_content()
            ),
            {},
        ),
        # No such notice.
        (None, {}),
    ],
)
async def test_an_answer_settles_nothing_but_its_own_notice(
    notice: Any, settled: dict[str, Any]
) -> None:
    adapter = _RecordingAdapter()
    core = _with_notice(_bridge(adapter), notice)

    await core.handle_outbound_message(RoomRef("!r:switch.local"), _answer(**settled))

    assert adapter.admin_calls == ["Changed `builder`, as helper asked"]
    assert adapter.settled == []


@pytest.mark.parametrize(
    ("draws_cards", "edits", "posted"),
    [
        # Where the notice draws its buttons: no command to type.
        (True, True, "⌛ Expired. Nothing changed."),
        # Where it is text, the message says what to type.
        (
            False,
            True,
            "⌛ Expired. Ada can reopen it with `!agent-change builder again`.",
        ),
        # Where its buttons can't be redrawn (WhatsApp), so the expired notice
        # never gains Ask again, the message says what to type.
        (
            True,
            False,
            "⌛ Expired. Ada can reopen it with `!agent-change builder again`.",
        ),
    ],
)
async def test_an_answer_names_no_command_where_the_notice_draws_buttons(
    draws_cards: bool, edits: bool, posted: str
) -> None:
    adapter = _RecordingAdapter()
    adapter.draws_cards = draws_cards
    adapter.edits_messages = edits
    notice = SimpleNamespace(
        room_id="room-uuid", body=NOTICE_BODY, content=_notice_content()
    )
    core = _with_notice(_bridge(adapter), notice)
    answer = replace(
        _answer(
            state="expired", text="⌛ Expired", brief="⌛ Expired. Nothing changed."
        ),
        body="⌛ Expired. Ada can reopen it with `!agent-change builder again`.",
    )

    await core.handle_outbound_message(RoomRef("!r:switch.local"), answer)

    assert adapter.admin_calls == [posted]
    # A notice that can't be redrawn is left as it was posted.
    assert len(adapter.settled) == (1 if edits else 0)


@pytest.mark.parametrize("opens_forms", [True, False])
async def test_a_secret_request_gets_an_answer_button_only_where_a_form_opens(
    opens_forms: bool,
) -> None:
    adapter = _RecordingAdapter()
    adapter.opens_forms = opens_forms
    text = requested_text("helper", "Ada")
    event = replace(_event(admin=True), body=text)
    event.content[SECRET_REQUEST_KEY] = "req-1"

    await _bridge(adapter).handle_outbound_message(RoomRef("!r:switch.local"), event)

    if opens_forms:
        assert adapter.card_calls == [
            (with_answer_button(text), parse_ui_spec(answer_card("req-1")), text, None)
        ]
        assert adapter.card_calls[0][0].endswith(
            "Only Ada can answer: press Answer to give it here, or use Switch Console or the dashboard."
        )
        assert adapter.admin_calls == []
    else:
        assert adapter.card_calls == []
        assert adapter.admin_calls == [text]
        assert text.endswith("Only Ada can answer, in Switch Console or the dashboard.")


@pytest.mark.parametrize(
    ("granted", "line"),
    [
        (True, "Ada gave the secret helper asked for."),
        (False, "Ada declined the secret helper asked for."),
    ],
)
async def test_the_room_sees_who_answered_a_secret_request_not_the_agent_text(
    granted: bool, line: str
) -> None:
    adapter = _RecordingAdapter()
    adapter.opens_forms = True
    event = replace(_event(admin=True), body=answer_text("req-1", granted))
    event.content[SECRET_REQUEST_FOR_KEY] = "agent-1"
    event.content[SECRET_REQUEST_STATE_KEY] = {
        "request_id": "req-1",
        "agent_id": "agent-1",
        "state": "granted" if granted else "declined",
        "brief": answered_text("helper", "Ada", granted),
    }

    await _bridge(adapter).handle_outbound_message(RoomRef("!r:switch.local"), event)

    assert adapter.admin_calls == [line]
    assert adapter.card_calls == []

"""WhatsApp's buttons: request cards, agent cards, notices and link prompts
drawn as reply buttons, lists and link buttons, and taps on them read back.

Against the same Graph API mocked at the HTTP transport as the adapter's own
tests, so what is asserted is what would reach Meta.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from switch_core.bridges.agent.agent_change_requests import notice_card
from switch_core.bridges.collaboration.adapter import (
    CardRejectedError,
    MessagePartlySent,
    RequestCard,
    RichContentFailed,
)
from switch_core.bridges.collaboration.models import (
    DirectMessageUnavailable,
    DirectPrompt,
    InboundInteraction,
)
from switch_core.bridges.collaboration.session.renderers import (
    RequestReference,
    position_action,
)
from switch_core.bridges.collaboration.whatsapp.adapter import WhatsAppAdapter
from switch_core.bridges.collaboration.whatsapp.errors import (
    WINDOW_CLOSED,
    WhatsAppRefused,
)
from switch_core.bridges.collaboration.whatsapp.interactive import (
    MAX_BODY,
    MAX_BUTTON_TITLE,
    MAX_ROW_TITLE,
    Choice,
    choices_message,
    fit,
    link_message,
)
from switch_core.db.models import ApprovalRequest
from switch_core.session_activity.cards import approval_request
from switch_core.ui_spec import UISpec, parse_ui_spec

from .test_whatsapp_adapter import (
    BUSINESS_NUMBER,
    HELPER,
    MESSAGES,
    OK,
    PERSON,
    PERSON_ID,
    FakeGraph,
    Heard,
    answers,
    deliver,
    inbound,
    listening,
    mock_graph,
    new_adapter,
    refusing,
    text,
)

CARD_REF = "wamid.card1"
# Enough to take a card past what WhatsApp shows above buttons, and short
# enough that the card can still be answered from the message.
LONG_DETAIL = ("word " * 19 + "\n") * 10


def card(
    *labels: str,
    detail: str | None = None,
    unavailable: str | None = None,
    questions: list[dict[str, Any]] | None = None,
) -> RequestCard:
    row = ApprovalRequest(
        agent_id="agent",
        session_id="session",
        request_id="req-1",
        turn_id="turn-1",
        kind="questions" if questions else "approval",
        title="Write the file?",
        detail=detail,
        options=[
            {"id": f"o{i}", "label": label, "decision": "accept"}
            for i, label in enumerate(labels, start=1)
        ],
        questions=questions or [],
        state="open",
        answer=None,
        answers=None,
        expires_at=None,
    )
    return RequestCard(
        approval_request(row, None),
        RequestReference(token="tok", handle="A1"),
        unavailable_reason=unavailable,
    )


def spec(
    *buttons: str, links: tuple[str, ...] = (), text: str = "Tests passed."
) -> UISpec:
    actions = [f"b{i}" for i in range(len(buttons))] + [
        f"l{i}" for i in range(len(links))
    ]
    elements: dict[str, Any] = {
        "card": {
            "type": "Card",
            "props": {"title": "Deploy 1.4.2"},
            "children": ["t", "a"],
        },
        "t": {"type": "Text", "props": {"content": text}, "children": []},
        "a": {"type": "Actions", "props": {}, "children": actions},
    }
    for i, label in enumerate(buttons):
        elements[f"b{i}"] = {
            "type": "Button",
            "props": {"id": f"act{i}", "label": label},
            "children": [],
        }
    for i, label in enumerate(links):
        elements[f"l{i}"] = {
            "type": "LinkButton",
            "props": {"label": label, "url": f"https://example.com/{i}"},
            "children": [],
        }
    return parse_ui_spec({"root": "card", "elements": elements})


def interactive(send: dict[str, Any]) -> dict[str, Any]:
    assert send["type"] == "interactive", send
    return send["interactive"]


def buttons(send: dict[str, Any]) -> list[tuple[str, str]]:
    drawn = interactive(send)
    assert drawn["type"] == "button", drawn
    return [(b["reply"]["id"], b["reply"]["title"]) for b in drawn["action"]["buttons"]]


def rows(send: dict[str, Any]) -> list[tuple[str, str]]:
    drawn = interactive(send)
    assert drawn["type"] == "list", drawn
    [section] = drawn["action"]["sections"]
    return [(r["id"], r["title"]) for r in section["rows"]]


def tap(reply_id: str, title: str, *, kind: str = "button_reply", **extra: Any):
    return inbound(
        {
            "id": "wamid.tap1",
            "type": "interactive",
            "interactive": {"type": kind, kind: {"id": reply_id, "title": title}},
            "context": {"from": BUSINESS_NUMBER, "id": CARD_REF},
            **extra,
        }
    )


class Pressed:
    def __init__(self) -> None:
        self.presses: list[InboundInteraction] = []
        self.during: Any = None

    async def press(self, interaction: InboundInteraction) -> None:
        self.presses.append(interaction)
        if self.during is not None:
            await self.during(interaction)


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> FakeGraph:
    return mock_graph(monkeypatch)


@pytest.fixture
async def adapter(graph: FakeGraph) -> AsyncIterator[WhatsAppAdapter]:
    adapter = new_adapter()
    yield adapter
    await adapter.stop()


@pytest.fixture
async def heard(adapter: WhatsAppAdapter) -> Heard:
    return await listening(adapter)


@pytest.fixture
async def pressed(adapter: WhatsAppAdapter, heard: Heard) -> Pressed:
    pressed = Pressed()
    adapter.set_interaction_handler(pressed.press)
    return pressed


class TestRequestCardsGetButtons:
    async def test_up_to_three_options_are_reply_buttons(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, pressed: Pressed
    ) -> None:
        ref = await adapter.post_rich(
            PERSON_ID, "helper", card("Allow", "Allow always", "Deny")
        )

        [send] = graph.sends()
        assert ref == "wamid.out1"
        assert send["recipient"] == PERSON_ID
        assert buttons(send) == [
            ("sw:tok:1", "1. Allow"),
            ("sw:tok:2", "2. Allow always"),
            ("sw:tok:3", "3. Deny"),
        ]
        body = interactive(send)["body"]["text"]
        assert body.startswith(HELPER)
        assert "Write the file?" in body
        # The buttons carry the options whole, so the body leaves them out.
        assert "Allow always" not in body
        assert "`A1`" in body

    async def test_four_to_ten_options_are_a_list(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, pressed: Pressed
    ) -> None:
        labels = [f"Option {n}" for n in range(1, 11)]

        await adapter.post_rich(PERSON_ID, "helper", card(*labels))

        [send] = graph.sends()
        assert rows(send) == [(f"sw:tok:{n}", f"{n}. Option {n}") for n in range(1, 11)]
        assert interactive(send)["action"]["button"] == "Choose an answer"

    async def test_a_label_too_long_for_its_button_is_kept_in_the_body(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, pressed: Pressed
    ) -> None:
        long = "Allow writing to every file in the workspace"

        await adapter.post_rich(PERSON_ID, "helper", card(long, "Deny"))

        [send] = graph.sends()
        [(_, cut), (_, deny)] = buttons(send)
        assert len(cut) <= MAX_BUTTON_TITLE
        assert cut.startswith("1. Allow") and cut.endswith("…")
        assert deny == "2. Deny"
        assert long in interactive(send)["body"]["text"]

    async def test_a_list_row_is_cut_to_its_own_limit(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, pressed: Pressed
    ) -> None:
        labels = ["A rather long option label here", "B", "C", "D"]

        await adapter.post_rich(PERSON_ID, "helper", card(*labels))

        [send] = graph.sends()
        assert all(len(title) <= MAX_ROW_TITLE for _, title in rows(send))

    @pytest.mark.parametrize(
        "content",
        [
            card(*[f"Option {n}" for n in range(1, 12)]),
            card(
                questions=[
                    {
                        "id": "q1",
                        "title": "Which?",
                        "prompt": "Pick all that apply",
                        "options": [
                            {"id": "a", "label": "A", "description": None},
                            {"id": "b", "label": "B", "description": None},
                        ],
                        "multi_select": True,
                        "allow_custom_answer": False,
                    }
                ]
            ),
            card("Allow", "Deny", unavailable="The agent's host is offline."),
        ],
        ids=["eleven options", "several at once", "can't be answered here"],
    )
    async def test_a_card_one_tap_cannot_answer_is_text(
        self,
        adapter: WhatsAppAdapter,
        graph: FakeGraph,
        pressed: Pressed,
        content: RequestCard,
    ) -> None:
        await adapter.post_rich(PERSON_ID, "helper", content)

        [send] = graph.sends()
        assert send["type"] == "text"

    async def test_without_a_core_to_take_taps_a_card_is_text(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        await adapter.post_rich(PERSON_ID, "helper", card("Allow", "Deny"))

        [send] = graph.sends()
        assert send["type"] == "text"
        assert "Allow" in send["text"]["body"]

    async def test_a_long_card_is_text_then_its_buttons_which_are_the_card(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, pressed: Pressed
    ) -> None:
        ref = await adapter.post_rich(
            PERSON_ID, "helper", card("Allow", "Deny", detail=LONG_DETAIL)
        )

        first, second = graph.sends()
        assert first["type"] == "text"
        # Every option is in the text, so it reads whole without the buttons.
        assert "Allow" in first["text"]["body"] and "Deny" in first["text"]["body"]
        assert interactive(second)["body"]["text"] == "Answer `A1`:"
        assert buttons(second) == [("sw:tok:1", "1. Allow"), ("sw:tok:2", "2. Deny")]
        assert ref == "wamid.out2"

    async def test_buttons_whatsapp_refuses_leave_the_card_as_text(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, pressed: Pressed
    ) -> None:
        graph.on("POST", MESSAGES, answers(refusing(400, 131009), OK))

        ref = await adapter.post_rich(PERSON_ID, "helper", card("Allow", "Deny"))

        refused, sent = graph.sends()
        assert refused["type"] == "interactive"
        assert sent["type"] == "text"
        assert "Allow" in sent["text"]["body"]
        assert ref == "wamid.ok1"

    async def test_a_long_cards_refused_buttons_leave_its_text_as_the_card(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, pressed: Pressed
    ) -> None:
        graph.on("POST", MESSAGES, answers(OK, refusing(400, 131009)))

        ref = await adapter.post_rich(
            PERSON_ID, "helper", card("Allow", "Deny", detail=LONG_DETAIL)
        )

        assert ref == "wamid.ok1"

    async def test_a_closed_chat_is_a_refusal_the_room_is_told(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, pressed: Pressed
    ) -> None:
        graph.on("POST", MESSAGES, refusing(400, 131047))

        with pytest.raises(RichContentFailed) as failed:
            await adapter.post_rich(PERSON_ID, "helper", card("Allow", "Deny"))

        assert "Allow" in failed.value.text
        assert len(graph.sends()) == 1


class TestTapsArePresses:
    async def test_a_button_tap_is_a_press_on_the_card_it_quotes(
        self,
        adapter: WhatsAppAdapter,
        graph: FakeGraph,
        heard: Heard,
        pressed: Pressed,
    ) -> None:
        await deliver(adapter, tap("sw:tok:2", "2. Deny"))

        [press] = pressed.presses
        assert press.channel_id == PERSON_ID
        assert press.sender_id == PERSON_ID
        assert press.sender_display_name == "Ada Lovelace"
        assert (press.action_id, press.value) == (position_action(2), "tok")
        assert press.message_ref == press.thread_ref == CARD_REF
        assert press.interaction_id == "wamid.tap1"
        assert heard.messages == []
        assert [r["message_id"] for r in graph.receipts()] == ["wamid.tap1"]

    async def test_a_list_tap_is_a_press_too(
        self, adapter: WhatsAppAdapter, heard: Heard, pressed: Pressed
    ) -> None:
        await deliver(adapter, tap("sw:tok:7", "7. Seven", kind="list_reply"))

        [press] = pressed.presses
        assert (press.action_id, press.value) == (position_action(7), "tok")

    @pytest.mark.parametrize(
        ("reply_id", "action"),
        [
            ("switch.ui:#3", ("switch.ui:#3", "")),
            ("switch.ui:confirm n0nce", ("switch.ui:confirm", "n0nce")),
            ("switch.ui:act0", ("switch.ui:act0", "act0")),
        ],
    )
    async def test_a_card_or_notice_button_names_itself(
        self,
        adapter: WhatsAppAdapter,
        pressed: Pressed,
        reply_id: str,
        action: tuple[str, str],
    ) -> None:
        await deliver(adapter, tap(reply_id, "Approve"))

        [press] = pressed.presses
        assert (press.action_id, press.value) == action

    @pytest.mark.parametrize("reply_id", ["someone-elses", "sw:tok:0", "sw::1"])
    async def test_a_tap_on_a_button_not_ours_is_relayed_as_what_it_says(
        self,
        adapter: WhatsAppAdapter,
        heard: Heard,
        pressed: Pressed,
        reply_id: str,
    ) -> None:
        await deliver(adapter, tap(reply_id, "Yes please"))

        assert pressed.presses == []
        [message] = heard.messages
        assert message.content == "Yes please"

    async def test_a_tap_naming_no_message_asks_for_the_answer_typed(
        self,
        adapter: WhatsAppAdapter,
        graph: FakeGraph,
        heard: Heard,
        pressed: Pressed,
    ) -> None:
        payload = tap("sw:tok:1", "1. Allow")
        del payload["entry"][0]["changes"][0]["value"]["messages"][0]["context"]

        await deliver(adapter, payload)

        assert pressed.presses == heard.messages == []
        [reply] = graph.sends()
        assert "type it" in reply["text"]["body"]

    async def test_a_refusal_is_told_quoting_the_card_and_naming_nobody(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, pressed: Pressed
    ) -> None:
        async def refuse(press: InboundInteraction) -> None:
            await adapter.tell_actor(
                press.channel_id,
                press.sender_id,
                press.sender_name,
                press.thread_ref,
                "Your answer to A1 did not land: it was answered already.",
            )

        pressed.during = refuse

        await deliver(adapter, tap("sw:tok:1", "1. Allow"))

        [reply] = graph.sends()
        assert reply["context"] == {"message_id": CARD_REF}
        assert reply["text"]["body"] == (
            "Your answer to A1 did not land: it was answered already."
        )


class TestAgentCards:
    async def test_buttons_are_named_by_their_place_on_the_card(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        ref = await adapter.send_ui_message(
            PERSON_ID,
            "helper",
            spec("Promote", "Hold", links=("Logs",)),
            "fallback",
            None,
            room_wide_mention=False,
        )

        [send] = graph.sends()
        assert ref == "wamid.out1"
        assert buttons(send) == [("switch.ui:#1", "Promote"), ("switch.ui:#2", "Hold")]
        body = interactive(send)["body"]["text"]
        assert body.startswith(HELPER)
        assert "Tests passed." in body
        assert "Promote" not in body
        # A link beside buttons is written into the text.
        assert "https://example.com/0" in body

    async def test_a_card_whose_one_control_is_a_link_gets_a_link_button(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        await adapter.send_ui_message(
            PERSON_ID,
            "helper",
            spec(links=("Open the run",)),
            "fallback",
            None,
            room_wide_mention=False,
        )

        [send] = graph.sends()
        drawn = interactive(send)
        assert drawn["type"] == "cta_url"
        assert drawn["action"]["parameters"] == {
            "display_text": "Open the run",
            "url": "https://example.com/0",
        }

    async def test_more_buttons_than_whatsapp_draws_sends_the_fallback(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        with pytest.raises(CardRejectedError):
            await adapter.send_ui_message(
                PERSON_ID,
                "helper",
                spec(*[f"B{n}" for n in range(11)]),
                "fallback",
                None,
                room_wide_mention=False,
            )

        assert graph.sends() == []

    async def test_a_card_whatsapp_refuses_sends_the_fallback(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("POST", MESSAGES, refusing(400, 131009))

        with pytest.raises(CardRejectedError):
            await adapter.send_ui_message(
                PERSON_ID,
                "helper",
                spec("Promote"),
                "fallback",
                None,
                room_wide_mention=False,
            )

    @pytest.mark.parametrize("text", ["Tests passed.", "y " * MAX_BODY])
    async def test_a_card_whatsapp_would_refuse_sends_only_the_fallback(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, text: str
    ) -> None:
        """A long card's text goes first, so its buttons are checked before
        anything is sent: the text alone would then be sent twice."""
        with pytest.raises(CardRejectedError):
            await adapter.send_ui_message(
                PERSON_ID,
                "helper",
                spec("   ", text=text),
                "fallback",
                None,
                room_wide_mention=False,
            )

        assert graph.sends() == []

    async def test_a_card_to_a_chat_whatsapp_closed_is_refused_as_text_would_be(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("POST", MESSAGES, refusing(400, 131047))

        with pytest.raises(WhatsAppRefused) as refused:
            await adapter.send_ui_message(
                PERSON_ID,
                "helper",
                spec("Promote"),
                "fallback",
                None,
                room_wide_mention=False,
            )

        assert refused.value.reason == WINDOW_CLOSED
        assert len(graph.sends()) == 1

    async def test_a_long_card_keeps_its_text_as_parts_of_the_buttons_message(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        long = parse_ui_spec(
            {
                "root": "card",
                "elements": {
                    "card": {"type": "Card", "props": {}, "children": ["t", "a"]},
                    "t": {
                        "type": "Text",
                        "props": {"content": "y" * (MAX_BODY + 10)},
                        "children": [],
                    },
                    "a": {"type": "Actions", "props": {}, "children": ["b"]},
                    "b": {
                        "type": "Button",
                        "props": {"id": "go", "label": "Go"},
                        "children": [],
                    },
                },
            }
        )

        ref = await adapter.send_ui_message(
            PERSON_ID, "helper", long, "fallback", None, room_wide_mention=False
        )

        first, second = graph.sends()
        assert first["type"] == "text"
        assert buttons(second) == [("switch.ui:#1", "Go")]
        assert ref == "wamid.out2"
        assert adapter.take_further_refs(ref) == ["wamid.out1"]

    async def test_a_long_cards_lost_buttons_are_told(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("POST", MESSAGES, answers(OK, refusing(400, 131009), OK))
        long = spec("Go", text="y " * MAX_BODY)

        with pytest.raises(MessagePartlySent) as partial:
            await adapter.send_ui_message(
                PERSON_ID, "helper", long, "fallback", None, room_wide_mention=False
            )

        assert partial.value.first_ref == "wamid.ok1"
        assert (partial.value.delivered, partial.value.total) == (1, 2)
        assert "Only 1 of 2 parts" in graph.sends()[-1]["text"]["body"]

    async def test_a_press_is_answered_with_what_was_chosen(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        press = InboundInteraction(
            channel_id=PERSON_ID,
            sender_id=PERSON_ID,
            sender_name="ada",
            sender_display_name="Ada",
            action_id="switch.ui:#1",
            value="",
            message_ref=CARD_REF,
            thread_ref=CARD_REF,
        )

        await adapter.settle_card_press(
            press, "Promote", author="helper", spec=spec("Promote"), body=""
        )

        [reply] = graph.sends()
        assert reply["context"] == {"message_id": CARD_REF}
        assert reply["text"]["body"] == "✅ You pressed *Promote*"


class TestNoticesGetApproveAndDrop:
    async def test_each_button_carries_its_action_and_the_requests_nonce(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        assert adapter.draws_admin_cards()

        await adapter.admin_card(
            PERSON_ID,
            "**helper** wants a new folder.",
            parse_ui_spec(notice_card("n0nce")),
            None,
            fallback="Reply `!agent-change helper confirm` within 10 minutes.",
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )

        [send] = graph.sends()
        assert buttons(send) == [
            ("switch.ui:confirm n0nce", "Approve"),
            ("switch.ui:drop n0nce", "Drop"),
        ]
        assert interactive(send)["body"]["text"] == (
            "*helper* wants a new folder. · expires in 10 minutes"
        )

    async def test_refused_buttons_leave_the_notice_saying_what_to_type(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("POST", MESSAGES, answers(refusing(400, 131009), OK))

        await adapter.admin_card(
            PERSON_ID,
            "helper wants a new folder.",
            parse_ui_spec(notice_card("n0nce")),
            None,
            fallback="Reply `!agent-change helper confirm` within 10 minutes.",
            expires_at=None,
        )

        sent = graph.sends()[-1]
        assert sent["type"] == "text"
        assert "!agent-change helper confirm" in sent["text"]["body"]


PROMPT = DirectPrompt(
    text="Tap the number Switch shows you.",
    token="ptok",
    labels=("12", "47", "83", "Not me"),
)


class TestLinkPrompts:
    async def test_a_prompt_is_a_list_of_the_numbers_and_not_me(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        assert adapter.direct_prompt_unavailable() is None

        ref = await adapter.send_direct_prompt(PERSON_ID, PROMPT)

        [send] = graph.sends()
        assert ref == "wamid.out1"
        assert send["recipient"] == PERSON_ID
        assert rows(send) == [
            ("sw:ptok:1", "12"),
            ("sw:ptok:2", "47"),
            ("sw:ptok:3", "83"),
            ("sw:ptok:4", "Not me"),
        ]

    async def test_a_closed_chat_falls_back_to_the_code(
        self, adapter: WhatsAppAdapter, graph: FakeGraph
    ) -> None:
        graph.on("POST", MESSAGES, refusing(400, 131047))

        with pytest.raises(DirectMessageUnavailable) as unavailable:
            await adapter.send_direct_prompt(PERSON_ID, PROMPT)

        assert "24 hours" in str(unavailable.value)
        assert str(unavailable.value).endswith("Use the code instead.")

    async def test_the_link_opens_the_chat_once_a_webhook_has_named_the_number(
        self, adapter: WhatsAppAdapter, heard: Heard
    ) -> None:
        assert adapter.direct_prompt_link("wamid.out1") is None

        await deliver(adapter, text("wamid.hi", "hi"))

        assert (
            adapter.direct_prompt_link("wamid.out1")
            == f"https://wa.me/{BUSINESS_NUMBER}"
        )

    async def test_the_answer_is_a_reply_to_the_prompt_in_the_chat_tapped(
        self, adapter: WhatsAppAdapter, graph: FakeGraph, pressed: Pressed
    ) -> None:
        async def settle(press: InboundInteraction) -> None:
            assert press.message_ref is not None
            await adapter.settle_direct_prompt(press.message_ref, "Linked **Ada**.")

        pressed.during = settle

        await deliver(adapter, tap("sw:ptok:2", "47", kind="list_reply"))

        [reply] = graph.sends()
        assert reply["to"] == PERSON
        assert reply["context"] == {"message_id": CARD_REF}
        assert reply["text"]["body"] == "Linked *Ada*."

    async def test_outside_a_tap_nothing_is_sent(
        self,
        adapter: WhatsAppAdapter,
        graph: FakeGraph,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.WARNING):
            await adapter.settle_direct_prompt("wamid.prompt", "Linked.")

        assert graph.sends() == []
        assert "not answered by a tap here" in caplog.text


def empty_tap(kind: str, quoting: str) -> dict[str, Any]:
    error = (
        {"code": 131051, "title": "Message type unknown"}
        if kind == "unsupported"
        else {"code": 131000, "title": "Something went wrong"}
    )
    return inbound(
        {
            "id": "wamid.empty1",
            "type": kind,
            **(
                {"interactive": {"type": "button_reply"}}
                if kind == "interactive"
                else {}
            ),
            "errors": [error],
            "context": {"from": BUSINESS_NUMBER, "id": quoting},
        }
    )


@pytest.mark.parametrize("kind", ["unsupported", "interactive"])
class TestEmptyTaps:
    """WhatsApp Web is known to deliver a tap on a button with nothing in it:
    reported both as an unsupported message and as an interactive one that
    has no reply in it, only an error."""

    async def test_one_quoting_a_card_is_told_what_to_type(
        self,
        kind: str,
        adapter: WhatsAppAdapter,
        graph: FakeGraph,
        heard: Heard,
        pressed: Pressed,
    ) -> None:
        card_ref = await adapter.post_rich(PERSON_ID, "helper", card("Allow", "Deny"))

        await deliver(adapter, empty_tap(kind, card_ref))

        assert pressed.presses == []
        assert heard.messages == []
        reply = graph.sends()[-1]
        assert reply["context"] == {"message_id": card_ref}
        assert reply["text"]["body"] == (
            "WhatsApp didn't pass on what you tapped. Type `A1` and the "
            "option's number instead, e.g. `A1 1`."
        )

    async def test_one_quoting_anything_else_is_relayed(
        self, kind: str, adapter: WhatsAppAdapter, graph: FakeGraph, heard: Heard
    ) -> None:
        await deliver(adapter, empty_tap(kind, "wamid.unknown"))

        [message] = heard.messages
        assert graph.sends() == []
        if kind == "unsupported":
            assert "does not deliver to businesses" in message.content


class TestPayloadsMetaWouldRefuse:
    def test_a_label_of_nothing_is_refused(self) -> None:
        with pytest.raises(ValueError, match="label"):
            fit(" \n ", MAX_BUTTON_TITLE)

    def test_two_choices_with_one_id_are_refused(self) -> None:
        with pytest.raises(ValueError, match="same id"):
            choices_message(
                "Pick one", [Choice("a", "One"), Choice("a", "Two")], opener="Pick"
            )

    @pytest.mark.parametrize("url", ["", "https://", "switchdash://open", "/relative"])
    def test_a_link_that_is_not_a_web_address_is_refused(self, url: str) -> None:
        with pytest.raises(ValueError, match="web address"):
            link_message("Open it", "Open", url)

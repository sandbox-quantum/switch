"""What Google Chat does the way the other platforms do: who answered a
card, what kind of space a room is bound to, answers given on the card, a
working card that keeps pace and goes away, people found in connected spaces,
files offered as a link, both event formats, and spaces made from Switch."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from switch_core.bridges.collaboration.adapter import (
    PlatformAdapter,
    RemovalFailed,
    RequestCard,
    RequestReference,
    RichContentThrottled,
    TurnActivity,
)
from switch_core.bridges.collaboration.google_chat import (
    adapter as google_chat_adapter,
)
from switch_core.bridges.collaboration.google_chat.adapter import (
    SPACE_WRITE_SPACING_SECONDS,
    GoogleChatAdapter,
)
from switch_core.bridges.collaboration.google_chat.cards import (
    FORM_ACTION,
    render_request_card,
    render_turn_activity_card,
)
from switch_core.bridges.collaboration.google_chat.client import (
    CHAT_API_BASE,
    GoogleChatClient,
    GoogleChatRefused,
)
from switch_core.bridges.collaboration.google_chat.consumer import (
    channel_type_of_space,
    chat_app_event,
    typed_answer,
)
from switch_core.bridges.collaboration.models import (
    BridgeCredentialError,
    BridgeOperationError,
    ChannelCreationUnsupported,
    ChannelType,
    InboundAppJoin,
    InboundCommand,
    InboundInteraction,
    InboundMessage,
    OutboundAttachment,
)
from switch_core.bridges.collaboration.session.form import (
    posted_form,
    resolve_text_answer,
)
from switch_core.bridges.collaboration.session.renderers import PICKS_ACTION, clock_step
from switch_core.bridges.collaboration.session.text import parse_text_answer
from switch_core.deeplinks import parse_console_link_path
from switch_core.sessions.contract import (
    Answer,
    ApprovalContent,
    ApprovalOption,
    ApprovalResult,
    Question,
    QuestionOption,
    QuestionsContent,
    QuestionsResult,
    RequestSettled,
    SnapshotRequest,
    TurnUpsert,
)

from .agent_senders import every_sender_an_agent
from .test_google_chat_adapter import _answering, _make_config


def _paragraphs(card: dict[str, Any]) -> list[str]:
    return [
        widget["textParagraph"]["text"]
        for section in card["card"]["sections"]
        for widget in section["widgets"]
        if "textParagraph" in widget
    ]


def _answered_approval(responder: str | None) -> RequestCard:
    request = SnapshotRequest(
        request_id="req-1",
        turn_id="turn-1",
        revision=2,
        state="resolved",
        content=ApprovalContent(
            kind="approval",
            title="Run shell command?",
            detail="ls",
            options=[
                ApprovalOption(option_id="once", label="Allow once", decision="accept"),
                ApprovalOption(option_id="deny", label="Deny", decision="decline"),
            ],
        ),
        expires_at=None,
        result=RequestSettled(
            type="request.settled",
            request_id="req-1",
            revision=2,
            outcome="answered",
            command_id=None,
            result=ApprovalResult(kind="approval", option_id="once"),
        ),
        decided_by=None,
    )
    return RequestCard(
        request=request,
        reference=RequestReference(token="tok", handle="a1"),
        responder_external_id=responder,
    )


class TestWhoAnsweredACard:
    @pytest.mark.asyncio
    async def test_an_answered_card_names_the_person_not_their_id(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.get_member = AsyncMock(
            return_value={"member": {"name": "users/1085", "displayName": "Ana <Dev>"}}
        )

        card = await adapter._card_of(
            "spaces/S1", "scout", _answered_approval("users/1085")
        )

        assert _paragraphs(card)[-1] == "<b>Decided: Allow once by Ana &lt;Dev&gt;</b>"
        adapter.client.get_member.assert_awaited_once_with("spaces/S1", "users/1085")

    @pytest.mark.asyncio
    async def test_a_name_already_heard_costs_no_lookup(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.get_member = AsyncMock()
        await adapter.consumer._name_of(
            {"name": "users/1085", "displayName": "Ana"}, "spaces/S1"
        )

        card = await adapter._card_of(
            "spaces/S1", "scout", _answered_approval("users/1085")
        )

        assert _paragraphs(card)[-1] == "<b>Decided: Allow once by Ana</b>"
        adapter.client.get_member.assert_not_called()

    @pytest.mark.asyncio
    async def test_someone_google_will_not_name_is_left_out(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.get_member = AsyncMock(
            side_effect=GoogleChatRefused("no", status=403)
        )

        card = await adapter._card_of(
            "spaces/S1", "scout", _answered_approval("users/1085")
        )

        assert _paragraphs(card)[-1] == "<b>Decided: Allow once</b>"


class TestKindsOfSpace:
    @pytest.mark.parametrize(
        ("space", "expected"),
        [
            ({"spaceType": "DIRECT_MESSAGE"}, "direct"),
            ({"spaceType": "DIRECT_MESSAGE", "singleUserBotDm": True}, "direct"),
            ({"type": "DM"}, "direct"),
            ({"spaceType": "GROUP_CHAT"}, "group"),
            (
                {"spaceType": "SPACE", "accessSettings": {"accessState": "PRIVATE"}},
                "channel_private",
            ),
            (
                {
                    "spaceType": "SPACE",
                    "accessSettings": {
                        "accessState": "DISCOVERABLE",
                        "audience": "audiences/default",
                    },
                },
                "channel_public",
            ),
            (
                {"type": "ROOM", "accessSettings": {"accessState": "PRIVATE"}},
                "channel_private",
            ),
            ({"spaceType": "SPACE"}, None),
            ({"name": "spaces/S1"}, None),
        ],
    )
    def test_a_space_is_typed_by_its_kind_and_who_can_find_it(
        self, space: dict[str, Any], expected: ChannelType | None
    ) -> None:
        assert channel_type_of_space(space) == expected

    @pytest.mark.asyncio
    async def test_a_named_space_with_no_access_settings_is_asked_about(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.get_space = AsyncMock(
            return_value={
                "name": "spaces/S1",
                "spaceType": "SPACE",
                "accessSettings": {"accessState": "DISCOVERABLE"},
            }
        )
        heard: list[InboundMessage] = []

        async def on_message(message: InboundMessage) -> None:
            heard.append(message)

        adapter.consumer.set_callbacks(on_message=on_message)
        payload = {
            "type": "MESSAGE",
            "space": {"name": "spaces/S1", "spaceType": "SPACE"},
            "message": {
                "name": "spaces/S1/messages/M1",
                "text": "hello",
                "sender": {"name": "users/1", "displayName": "Ana", "type": "HUMAN"},
            },
        }

        assert await adapter.consumer._handle_interaction_event(payload, "evt-1")

        assert [m.channel_type for m in heard] == ["channel_public"]
        assert await adapter.get_channel_type("spaces/S1") == "channel_public"
        adapter.client.get_space.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_space_google_will_not_describe_is_never_filed_public(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.get_space = AsyncMock(
            side_effect=GoogleChatRefused("no", status=500)
        )
        adapter.workspace_events_mgr.ensure_space_subscription = AsyncMock()
        joins: list[InboundAppJoin] = []

        async def on_app_joined(join: InboundAppJoin) -> None:
            joins.append(join)

        adapter.consumer.set_callbacks(on_app_joined=on_app_joined)
        payload = {
            "type": "ADDED_TO_SPACE",
            "space": {"name": "spaces/S1", "spaceType": "SPACE"},
            "user": {"name": "users/1"},
        }

        assert await adapter.consumer._handle_interaction_event(payload, "evt-1")

        assert [j.channel_type for j in joins] == ["channel_private"]
        assert "spaces/S1" not in adapter._channel_types

    @pytest.mark.asyncio
    async def test_a_group_chat_joined_is_a_group(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.workspace_events_mgr.ensure_space_subscription = AsyncMock()
        joins: list[InboundAppJoin] = []

        async def on_app_joined(join: InboundAppJoin) -> None:
            joins.append(join)

        adapter.consumer.set_callbacks(on_app_joined=on_app_joined)
        payload = {
            "type": "ADDED_TO_SPACE",
            "space": {"name": "spaces/G1", "spaceType": "GROUP_CHAT"},
            "user": {"name": "users/1"},
        }

        assert await adapter.consumer._handle_interaction_event(payload, "evt-1")

        assert [j.channel_type for j in joins] == ["group"]

    @pytest.mark.asyncio
    async def test_a_refresh_reports_each_space_s_kind_to_the_bridge(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter._channel_types["spaces/S1"] = "channel_public"
        spaces = {
            "spaces/S1": {
                "spaceType": "SPACE",
                "accessSettings": {"accessState": "PRIVATE"},
            },
            "spaces/S3": {
                "spaceType": "SPACE",
                "accessSettings": {"accessState": "DISCOVERABLE"},
            },
        }

        async def get_space(space_id: str) -> dict[str, Any]:
            if space_id not in spaces:
                raise GoogleChatRefused("gone", status=404)
            return spaces[space_id]

        adapter.client.get_space = AsyncMock(side_effect=get_space)
        learned: list[tuple[str, ChannelType]] = []

        async def on_type(channel_id: str, channel_type: ChannelType) -> None:
            learned.append((channel_id, channel_type))

        adapter.set_channel_type_handler(on_type)

        await adapter.refresh_channel_types(["spaces/S1", "spaces/S2", "spaces/S3"])

        assert learned == [
            ("spaces/S1", "channel_private"),
            ("spaces/S3", "channel_public"),
        ]
        assert await adapter.get_channel_type("spaces/S1") == "channel_private"


def _question(
    question_id: str,
    *,
    options: list[str] | None = None,
    multi: bool = False,
    written: bool = False,
    title: str = "Database",
) -> Question:
    return Question(
        question_id=question_id,
        title=title,
        prompt="Which one?",
        options=[
            QuestionOption(
                option_id=f"{question_id}-{n}", label=label, description=None
            )
            for n, label in enumerate(options or [], start=1)
        ],
        multi_select=multi,
        allow_custom_answer=written,
    )


def _questions(*questions: Question, state: str = "open") -> RequestCard:
    request = SnapshotRequest(
        request_id="req-q",
        turn_id="turn-1",
        revision=1,
        state=state,
        content=QuestionsContent(
            kind="questions", title="Input needed", questions=list(questions)
        ),
        expires_at=None,
        result=None,
        decided_by=None,
    )
    return RequestCard(
        request=request, reference=RequestReference(token="tok-q", handle="A7")
    )


def _widgets(card: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [
        widget[kind]
        for section in card["card"]["sections"]
        for widget in section["widgets"]
        if kind in widget
    ]


def _buttons(card: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        button
        for button_list in _widgets(card, "buttonList")
        for button in button_list["buttons"]
    ]


def _parameters(button: dict[str, Any]) -> dict[str, str]:
    return {
        parameter["key"]: parameter["value"]
        for parameter in button["onClick"]["action"]["parameters"]
    }


def _submitted(
    inputs: dict[str, list[str]],
    *,
    action_id: str,
    handle: str = "A7",
) -> dict[str, Any]:
    """The CARD_CLICKED event a press on a card's Submit button delivers,
    with what its inputs held."""
    return {
        "type": "CARD_CLICKED",
        "eventTime": "2026-12-10T10:00:00.000000Z",
        "space": {
            "name": "spaces/S1",
            "spaceType": "SPACE",
            "accessSettings": {"accessState": "PRIVATE"},
        },
        "user": {"name": "users/1085", "displayName": "Ana", "type": "HUMAN"},
        "message": {
            "name": "spaces/S1/messages/T1.CARD",
            "thread": {"name": "spaces/S1/threads/T1"},
            "sender": {"name": "users/999", "type": "BOT"},
            "threadReply": True,
        },
        "action": {
            "actionMethodName": "card_action",
            "parameters": [
                {"key": "token", "value": "tok-q"},
                {"key": "action_id", "value": action_id},
                {"key": "handle", "value": handle},
            ],
        },
        "common": {
            "formInputs": {
                name: {"stringInputs": {"value": values}}
                for name, values in inputs.items()
            }
        },
    }


def _resolved(card: RequestCard, typed: str) -> Any:
    """What core makes of a typed answer to `card`."""
    answer = parse_text_answer(typed)
    assert answer is not None, typed
    return resolve_text_answer(posted_form(card.request), answer)


class TestQuestionCardInputs:
    def test_one_choice_is_a_button_per_option(self) -> None:
        card = render_request_card(
            _questions(_question("q1", options=["Postgres", "MySQL"])), "Scout"
        )

        assert [b["text"] for b in _buttons(card)] == ["Postgres", "MySQL"]
        assert _parameters(_buttons(card)[1]) == {
            "token": "tok-q",
            "action_id": "switch:request-option:2",
        }
        assert not _widgets(card, "selectionInput")
        assert "A7 1" in _paragraphs(card)[-1]

    def test_several_options_are_ticked_and_sent_as_picks(self) -> None:
        card = render_request_card(
            _questions(_question("q1", options=["A <b>", "B & C"], multi=True)),
            "Scout",
        )

        (ticks,) = _widgets(card, "selectionInput")
        assert ticks["name"] == "q1_options"
        assert ticks["type"] == "CHECK_BOX"
        assert [(item["text"], item["value"]) for item in ticks["items"]] == [
            ("1. A <​b>", "1"),
            ("2. B &​ C", "2"),
        ]
        (submit,) = _buttons(card)
        assert submit["text"] == "Submit"
        assert _parameters(submit) == {
            "token": "tok-q",
            "action_id": PICKS_ACTION,
            "handle": "A7",
        }

    def test_a_written_answer_gets_a_text_box_and_a_short_note(self) -> None:
        card = render_request_card(_questions(_question("q1", written=True)), "Scout")

        (box,) = _widgets(card, "textInput")
        assert box["name"] == "q1_text"
        assert box["validation"] == {"characterLimit": 300}
        assert _parameters(_buttons(card)[0])["action_id"] == FORM_ACTION
        assert _paragraphs(card)[-1] == (
            '<i>Or reply in this thread, mentioning the Switch app first in a space: <b>A7 "your answer"</b></i>'
        )

    def test_several_questions_each_get_their_inputs_and_one_submit(self) -> None:
        card = render_request_card(
            _questions(
                _question("q1", options=["Postgres", "MySQL"], written=True),
                _question("q2", options=["eu", "us"], multi=True),
                _question("q3", title="Why <now>?", written=True),
            ),
            "Scout",
        )

        assert [(s["name"], s["type"]) for s in _widgets(card, "selectionInput")] == [
            ("q1_options", "RADIO_BUTTON"),
            ("q2_options", "CHECK_BOX"),
        ]
        assert [t["name"] for t in _widgets(card, "textInput")] == [
            "q1_text",
            "q3_text",
        ]
        assert [b["text"] for b in _buttons(card)] == ["Submit"]
        assert "<b>3. Why &lt;now&gt;?</b>" in _paragraphs(card)[2]
        assert 'A7 q1=1; q2=1,2; q3="your answer"' in _paragraphs(card)[-1].replace(
            "&quot;", '"'
        )

    def test_an_answered_or_unanswerable_card_offers_no_inputs(self) -> None:
        answered = render_request_card(
            _questions(_question("q1", written=True), state="resolved"),
            "Scout",
            responder_name="Ana",
        )
        stuck = render_request_card(_questions(_question("q1")), "Scout")

        for card in (answered, stuck):
            assert not _widgets(card, "textInput")
            assert not _buttons(card)
        assert _paragraphs(answered)[-1] == "<b>Answers submitted by Ana.</b>"
        assert "cannot be answered" in _paragraphs(stuck)[-1]


class TestSubmittedCardInputs:
    @pytest.mark.asyncio
    async def test_ticked_options_reach_core_as_picked_positions(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        pressed: list[InboundInteraction] = []

        async def on_interaction(interaction: InboundInteraction) -> None:
            pressed.append(interaction)

        adapter.consumer.set_callbacks(on_interaction=on_interaction)
        payload = _submitted({"q1_options": ["1", "3"]}, action_id=PICKS_ACTION)

        assert await adapter.consumer._handle_interaction_event(payload, "evt-1")

        (press,) = pressed
        assert press.action_id == PICKS_ACTION
        assert press.picked == ["1", "3"]
        assert press.value == "tok-q"
        assert press.message_ref == "spaces/S1/messages/T1.CARD"
        assert press.sender_id == "users/1085"

    @pytest.mark.asyncio
    async def test_a_submitted_form_reaches_core_as_the_typed_answer(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        heard: list[InboundMessage] = []

        async def on_message(message: InboundMessage) -> None:
            heard.append(message)

        adapter.consumer.set_callbacks(on_message=on_message)
        payload = _submitted(
            {
                "q1_options": ["2"],
                "q1_text": ['  the "old" one; not q2=1  '],
                "q2_options": ["1", "2"],
                "q3_text": ["because\nit's due"],
                "unrelated": ["x"],
            },
            action_id=FORM_ACTION,
        )

        assert await adapter.consumer._handle_interaction_event(payload, "evt-9")
        # A redelivery of the same press hands nothing in twice.
        assert await adapter.consumer._handle_interaction_event(payload, "evt-9")

        (message,) = heard
        assert message.sender_id == "users/1085"
        assert message.sender_name == "Ana"
        assert message.channel_type == "channel_private"
        assert message.message_ref == "spaces/S1/messages/T1.CARD-answer-evt-9"
        assert message.root_id == "spaces/S1/messages/T1.T1"
        card = _questions(
            _question("q1", options=["Postgres", "MySQL"], written=True),
            _question("q2", options=["eu", "us"], multi=True),
            _question("q3", written=True),
        )
        assert _resolved(card, message.content) == QuestionsResult(
            kind="questions",
            answers=[
                Answer(
                    question_id="q1",
                    selected_option_ids=["q1-2"],
                    custom_text='the "old" one; not q2=1',
                ),
                Answer(
                    question_id="q2",
                    selected_option_ids=["q2-1", "q2-2"],
                    custom_text=None,
                ),
                Answer(
                    question_id="q3",
                    selected_option_ids=[],
                    custom_text="because\nit's due",
                ),
            ],
        )
        # An agent's reply to the answer goes in the card's thread.
        assert await adapter._thread_for(message.message_ref) == "spaces/S1/threads/T1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("inputs", "reason"),
        [
            ({"q1_text": ["   "]}, "nothing was filled in"),
            ({"q1_text": ["x" * 600]}, "too long"),
        ],
    )
    async def test_inputs_core_could_not_read_are_told_not_relayed(
        self, inputs: dict[str, list[str]], reason: str
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        heard: list[InboundMessage] = []
        told: list[tuple[str, str, str, str | None, str]] = []

        async def on_message(message: InboundMessage) -> None:
            heard.append(message)

        async def on_tell(
            space: str, user: str, name: str, thread: str | None, text: str
        ) -> None:
            told.append((space, user, name, thread, text))

        adapter.consumer.set_callbacks(on_message=on_message, on_tell=on_tell)

        assert await adapter.consumer._handle_interaction_event(
            _submitted(inputs, action_id=FORM_ACTION), "evt-1"
        )

        assert heard == []
        ((space, user, name, thread, text),) = told
        assert (space, user, name) == ("spaces/S1", "users/1085", "Ana")
        assert thread == "spaces/S1/messages/T1.T1"
        assert text.startswith("Your answer to A7 did not land, because")
        assert reason in text

    def test_a_written_answer_using_every_quotation_mark_still_reads(self) -> None:
        awkward = 'say "hi", it\'s “fine” and ‘ok’'
        typed = typed_answer(
            "A7",
            {
                "common": {
                    "formInputs": {"q1_text": {"stringInputs": {"value": [awkward]}}}
                }
            },
        )

        assert typed is not None
        resolved = _resolved(_questions(_question("q1", written=True)), typed)
        assert resolved.answers[0].custom_text == awkward.replace("”", '"')


def _activity(status: str, elapsed: float) -> TurnActivity:
    turn = TurnUpsert(
        type="turn.upsert", turn_id="turn-1", status=status, command_id=None
    )
    return TurnActivity(items=[], turn=turn, elapsed_seconds=elapsed)


class TestWorkingCard:
    def test_a_running_turn_is_redrawn_for_its_clock_and_removed_when_done(
        self,
    ) -> None:
        assert GoogleChatAdapter.redraws_for_elapsed_time is True
        # One edit a turn every few seconds, under a write a second a space.
        assert clock_step(0, GoogleChatAdapter.clock_schedule) >= 3.0
        assert GoogleChatAdapter.removes_finished_status is True
        assert GoogleChatAdapter.keeps_stopped_status is True

    def test_a_running_card_counts_seconds(self) -> None:
        card = render_turn_activity_card(_activity("running", 17.4), "Scout")

        assert card["card"]["header"]["subtitle"].endswith("17s")

    @pytest.mark.asyncio
    async def test_a_redraw_gives_way_to_a_write_just_made_in_the_space(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.patch_message = AsyncMock(return_value={})
        adapter.client._note_space_write("spaces/S1/messages/T.ANSWER")

        with pytest.raises(RichContentThrottled) as held:
            await adapter.update_rich(
                "spaces/S1",
                "scout",
                "spaces/S1/messages/T.CARD",
                _activity("running", 5),
                None,
            )

        assert 0 < held.value.retry_after <= SPACE_WRITE_SPACING_SECONDS
        adapter.client.patch_message.assert_not_called()

        # Another space's writes hold nothing back here, and neither does one
        # made more than the spacing ago.
        await adapter.update_rich(
            "spaces/S2",
            "scout",
            "spaces/S2/messages/T.CARD",
            _activity("running", 5),
            None,
        )
        adapter.client._space_written_at["spaces/S1"] -= SPACE_WRITE_SPACING_SECONDS
        await adapter.update_rich(
            "spaces/S1",
            "scout",
            "spaces/S1/messages/T.CARD",
            _activity("running", 10),
            None,
        )
        assert adapter.client.patch_message.await_count == 2

    @pytest.mark.asyncio
    async def test_a_rate_limited_redraw_holds_the_clock_back(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.patch_message = AsyncMock(
            side_effect=GoogleChatRefused("slow down", status=429, retry_after=12.0)
        )
        assert adapter.rich_updates_held_for() == 0.0

        with pytest.raises(RichContentThrottled) as held:
            await adapter.update_rich(
                "spaces/S1",
                "scout",
                "spaces/S1/messages/T.CARD",
                _activity("running", 5),
                None,
            )

        assert held.value.retry_after == 12.0
        assert 11.0 < adapter.rich_updates_held_for() <= 12.0

    @pytest.mark.asyncio
    async def test_a_finished_card_is_deleted_and_one_already_gone_counts(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.delete_message = AsyncMock()

        await adapter.remove_publication("spaces/S1", "spaces/S1/messages/T.CARD")
        adapter.client.delete_message.assert_awaited_once_with(
            "spaces/S1/messages/T.CARD"
        )

        adapter.client.delete_message = AsyncMock(
            side_effect=GoogleChatRefused("gone", status=404)
        )
        await adapter.remove_publication("spaces/S1", "spaces/S1/messages/T.CARD")

    @pytest.mark.asyncio
    async def test_a_card_google_keeps_is_not_reported_removed(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.delete_message = AsyncMock(
            side_effect=GoogleChatRefused("no", status=403)
        )
        with pytest.raises(RemovalFailed):
            await adapter.remove_publication("spaces/S1", "spaces/S1/messages/T.CARD")

        adapter.client.delete_message = AsyncMock(
            side_effect=GoogleChatRefused("slow down", status=429, retry_after=4.0)
        )
        with pytest.raises(RichContentThrottled) as held:
            await adapter.remove_publication("spaces/S1", "spaces/S1/messages/T.CARD")
        assert held.value.retry_after == 4.0

        adapter.client.delete_message = AsyncMock(
            side_effect=BridgeOperationError("Network error")
        )
        with pytest.raises(RemovalFailed):
            await adapter.remove_publication("spaces/S1", "spaces/S1/messages/T.CARD")


def _membership(user: str, name: str | None, kind: str = "HUMAN") -> dict[str, Any]:
    member: dict[str, Any] = {"name": f"users/{user}", "type": kind}
    if name is not None:
        member["displayName"] = name
    return {
        "name": f"spaces/S/members/{user}",
        "state": "JOINED",
        "role": "ROLE_MEMBER",
        "member": member,
    }


class TestPeopleInConnectedSpaces:
    def test_the_flag_agrees_with_what_the_adapter_does(self) -> None:
        assert GoogleChatAdapter.supports_directory_search is True
        assert (
            GoogleChatAdapter.search_directory_users
            is not PlatformAdapter.search_directory_users
        )

    @pytest.mark.asyncio
    async def test_people_are_found_by_name_among_the_spaces_members(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.list_spaces = AsyncMock(
            return_value=[
                {"name": "spaces/S1", "spaceType": "SPACE"},
                {"name": "spaces/S2", "spaceType": "GROUP_CHAT"},
                {"name": "spaces/S3", "spaceType": "SPACE"},
            ]
        )
        members = {
            "spaces/S1": [
                _membership("1", "Ana Silva"),
                _membership("2", "Bruno Santana"),
                _membership("9", "Helper bot", "BOT"),
                {"name": "spaces/S1/members/g", "groupMember": {"name": "groups/g"}},
            ],
            "spaces/S2": [_membership("1", "Ana Silva"), _membership("3", None)],
        }

        async def list_members(space: str, *, limit: int) -> list[dict[str, Any]]:
            if space not in members:
                raise GoogleChatRefused("no", status=403)
            return members[space]

        adapter.client.list_members = AsyncMock(side_effect=list_members)

        found = await adapter.search_directory_users(" ANA s")
        assert [(p.external_user_id, p.username, p.display_name) for p in found] == [
            ("users/1", "Ana Silva", "Ana Silva")
        ]
        assert found[0].email is None and found[0].has_handle is False

        both = await adapter.search_directory_users("ana")
        assert [p.display_name for p in both] == ["Ana Silva", "Bruno Santana"]
        assert await adapter.search_directory_users("  ") == []
        # One reading of the spaces served every search.
        adapter.client.list_spaces.assert_awaited_once()
        assert adapter.client.list_members.await_count == 3

    @pytest.mark.asyncio
    async def test_the_members_are_read_again_once_the_reading_is_stale(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.list_spaces = AsyncMock(return_value=[{"name": "spaces/S1"}])
        adapter.client.list_members = AsyncMock(return_value=[_membership("1", "Ana")])

        assert len(await adapter.search_directory_users("ana")) == 1
        adapter.client.list_members = AsyncMock(
            return_value=[_membership("1", "Ana"), _membership("2", "Anabela")]
        )
        assert len(await adapter.search_directory_users("ana")) == 1
        adapter._directory_stale_at = 0.0
        assert len(await adapter.search_directory_users("ana")) == 2

    @pytest.mark.asyncio
    async def test_a_reading_is_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(google_chat_adapter, "DIRECTORY_MAX_SPACES", 2)
        monkeypatch.setattr(google_chat_adapter, "DIRECTORY_MAX_PEOPLE", 3)
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.list_spaces = AsyncMock(
            return_value=[{"name": f"spaces/S{n}"} for n in range(5)]
        )
        asked: list[tuple[str, int]] = []

        async def list_members(space: str, *, limit: int) -> list[dict[str, Any]]:
            asked.append((space, limit))
            return [_membership(f"{space}-{n}", f"Person {n}") for n in range(limit)][
                :2
            ]

        adapter.client.list_members = AsyncMock(side_effect=list_members)

        found = await adapter.search_directory_users("person")

        assert asked == [("spaces/S0", 3), ("spaces/S1", 1)]
        assert len(found) == 3

    @pytest.mark.asyncio
    async def test_spaces_google_will_not_list_fail_the_search(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.list_spaces = AsyncMock(
            side_effect=BridgeOperationError("Google Chat could not list spaces")
        )

        with pytest.raises(RuntimeError, match="would not list"):
            await adapter.search_directory_users("ana")

    @pytest.mark.asyncio
    async def test_a_space_s_members_are_read_page_by_page(self) -> None:
        pages = [
            httpx.Response(
                200,
                json={"memberships": [_membership("1", "Ana")], "nextPageToken": "p2"},
            ),
            httpx.Response(200, json={"memberships": [_membership("2", "Bruno")]}),
        ]
        client = _answering(pages)

        listed = await client.list_members("spaces/S1", limit=10)

        assert [m["member"]["displayName"] for m in listed] == ["Ana", "Bruno"]
        first, second = client._http_client.request.await_args_list
        assert first.args[1].endswith("/spaces/S1/members")
        assert first.kwargs["params"] == {"pageSize": 1000}
        assert second.kwargs["params"] == {"pageSize": 1000, "pageToken": "p2"}


class TestFilesAsALink:
    @pytest.mark.asyncio
    async def test_files_are_listed_on_a_card_that_opens_the_room(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter._room_link = AsyncMock(  # type: ignore[method-assign]
            return_value="https://switch.example/deeplink/open/room/room-1"
        )
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/OUT_1"}
        )

        ref = await adapter.send_attachments(
            channel_id="spaces/S1",
            sender_name="scout",
            files=[
                OutboundAttachment(
                    filename="q3 <draft>.pdf",
                    mimetype="application/pdf",
                    data=b"x" * 2048,
                ),
                OutboundAttachment(filename="b.csv", mimetype="text/csv", data=b"22"),
            ],
            caption="Here are the results",
        )

        assert ref == "spaces/S1/messages/OUT_1"
        adapter.client.create_message.assert_awaited_once()
        sent = adapter.client.create_message.call_args[1]
        assert "Here are the results" in sent["text"]
        assert "📎 2 files are in the Switch room." in sent["text"]
        (card,) = sent["cards_v2"]
        assert _widgets(card, "decoratedText") == [
            {"text": "q3 &lt;draft&gt;.pdf", "bottomLabel": "2 KB"},
            {"text": "b.csv", "bottomLabel": "2 bytes"},
        ]
        (button,) = _buttons(card)
        assert button == {
            "text": "Open in Switch",
            "onClick": {
                "openLink": {"url": "https://switch.example/deeplink/open/room/room-1"}
            },
        }

    @pytest.mark.asyncio
    async def test_one_file_of_unknown_size_is_named_in_the_words_too(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter._room_link = AsyncMock(  # type: ignore[method-assign]
            return_value="https://switch.example/deeplink/open/room/room-1"
        )
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/OUT_1"}
        )

        await adapter.send_unrelayed_attachment(
            "spaces/S1", "scout", "big.zip", None, caption=None, thread_root_id=None
        )

        sent = adapter.client.create_message.call_args[1]
        assert "📎 big.zip is in the Switch room." in sent["text"]
        assert _widgets(sent["cards_v2"][0], "decoratedText") == [{"text": "big.zip"}]

    @pytest.mark.asyncio
    async def test_without_a_public_address_the_notice_is_words_only(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/OUT_1"}
        )

        await adapter.send_attachment(
            "spaces/S1", "scout", "a.csv", "text/csv", b"1", caption=None
        )

        sent = adapter.client.create_message.call_args[1]
        assert "cards_v2" not in sent
        assert "a.csv (1 bytes) wasn't sent to Google Chat" in sent["text"]

    @pytest.mark.asyncio
    async def test_the_link_is_the_server_s_handoff_to_the_space_s_room(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.set_gateway_public_url("https://switch.example/")
        adapter.set_tenant_id("tenant-1")
        adapter.set_bridge_id("bridge-1")
        session = MagicMock()
        factory = MagicMock()
        factory.return_value.__aenter__ = AsyncMock(return_value=session)
        factory.return_value.__aexit__ = AsyncMock(return_value=None)
        adapter.set_session_factory(factory)
        room = MagicMock()
        room.id = "0d5c1a52-room"
        adapter._room_store.get_by_external_channel = AsyncMock(return_value=room)

        with patch.object(google_chat_adapter, "tenant_session", _plain_session):
            link = await adapter._room_link("spaces/S1")
            adapter._room_store.get_by_external_channel.assert_awaited_once_with(
                session, "bridge-1", "spaces/S1"
            )
            adapter._room_store.get_by_external_channel = AsyncMock(return_value=None)
            assert await adapter._room_link("spaces/S2") is None
            adapter._room_store.get_by_external_channel = AsyncMock(
                side_effect=RuntimeError("database is away")
            )
            assert await adapter._room_link("spaces/S1") is None

        assert link == "https://switch.example/deeplink/open/room/0d5c1a52-room"
        parsed = parse_console_link_path("room/0d5c1a52-room", "")
        assert parsed is not None and parsed.page == "room"

    @pytest.mark.asyncio
    async def test_no_public_address_means_no_link_and_no_lookup(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.set_tenant_id("tenant-1")
        adapter.set_bridge_id("bridge-1")
        adapter.set_session_factory(MagicMock())
        adapter._room_store.get_by_external_channel = AsyncMock()

        assert await adapter._room_link("spaces/S1") is None
        adapter._room_store.get_by_external_channel.assert_not_called()


def _plain_session(factory: Any, tenant_id: str) -> Any:
    """`tenant_session` without a database: the factory's own session."""
    return factory()


_ADD_ON_SPACE = {
    "name": "spaces/S1",
    "type": "ROOM",
    "spaceType": "SPACE",
    "displayName": "Launch",
    "accessSettings": {"accessState": "PRIVATE"},
}
_ADD_ON_USER = {"name": "users/1085", "displayName": "Ana", "type": "HUMAN"}


def _add_on(payload_key: str, body: dict[str, Any], **common: Any) -> dict[str, Any]:
    """An interaction as Google sends it to a Chat app built as a Workspace
    add-on: the documented `EventObject`, with the interaction under one key
    of `chat`."""
    return {
        "commonEventObject": {
            "hostApp": "CHAT",
            "platform": "WEB",
            "userLocale": "en",
            **common,
        },
        "chat": {
            "user": _ADD_ON_USER,
            "eventTime": "2026-12-10T10:00:00.000000Z",
            payload_key: {"space": _ADD_ON_SPACE, **body},
        },
        "authorizationEventObject": {"systemIdToken": "redacted"},
    }


class TestWorkspaceAddOnEvents:
    def test_an_event_in_the_chat_app_s_own_shape_is_left_alone(self) -> None:
        event = {"type": "MESSAGE", "space": {"name": "spaces/S1"}, "message": {}}

        assert chat_app_event(event) is event

    def test_an_add_on_event_of_no_known_kind_is_left_alone(self) -> None:
        event = _add_on("widgetUpdatedPayload", {})

        assert chat_app_event(event) is event

    @pytest.mark.asyncio
    async def test_a_message_reaches_the_room(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        heard: list[InboundMessage] = []

        async def on_message(message: InboundMessage) -> None:
            heard.append(message)

        adapter.consumer.set_callbacks(on_message=on_message)
        event = _add_on(
            "messagePayload",
            {
                "message": {
                    "name": "spaces/S1/messages/M1.M1",
                    "sender": _ADD_ON_USER,
                    "text": "@Switch hello there",
                    "argumentText": " hello there",
                    "thread": {"name": "spaces/S1/threads/M1"},
                    "space": _ADD_ON_SPACE,
                    "annotations": [
                        {
                            "type": "USER_MENTION",
                            "startIndex": 0,
                            "length": 7,
                            "userMention": {
                                "user": {"name": "users/999", "type": "BOT"},
                                "type": "MENTION",
                            },
                        }
                    ],
                }
            },
        )

        assert await adapter.consumer._handle_interaction_event(event, "evt-1")

        (message,) = heard
        assert message.content == "hello there"
        assert message.sender_id == "users/1085"
        assert message.sender_name == "Ana"
        assert message.channel_id == "spaces/S1"
        assert message.channel_type == "channel_private"
        assert message.channel_name == "Launch"
        assert message.message_ref == "spaces/S1/messages/M1.M1"
        assert message.self_mention_token == "bot"

    @pytest.mark.asyncio
    async def test_being_added_to_a_space_makes_its_room(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.workspace_events_mgr.ensure_space_subscription = AsyncMock()
        joins: list[InboundAppJoin] = []

        async def on_app_joined(join: InboundAppJoin) -> None:
            joins.append(join)

        adapter.consumer.set_callbacks(on_app_joined=on_app_joined)
        event = _add_on("addedToSpacePayload", {"interactionAdd": False})

        assert await adapter.consumer._handle_interaction_event(event, "evt-1")

        (join,) = joins
        assert join.channel_id == "spaces/S1"
        assert join.channel_type == "channel_private"
        assert join.channel_name == "Launch"
        assert join.added_by_external_user_id == "users/1085"
        adapter.workspace_events_mgr.ensure_space_subscription.assert_awaited_once_with(
            "spaces/S1"
        )

    @pytest.mark.asyncio
    async def test_being_removed_from_a_space_is_taken_without_a_lookup(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.get_space = AsyncMock()
        event = _add_on("removedFromSpacePayload", {})
        event["chat"]["removedFromSpacePayload"]["space"] = {"name": "spaces/S1"}

        assert await adapter.consumer._handle_interaction_event(event, "evt-1")
        adapter.client.get_space.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_button_press_reaches_core_with_its_parameters_and_inputs(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        pressed: list[InboundInteraction] = []

        async def on_interaction(interaction: InboundInteraction) -> None:
            pressed.append(interaction)

        adapter.consumer.set_callbacks(on_interaction=on_interaction)
        event = _add_on(
            "buttonClickedPayload",
            {
                "message": {
                    "name": "spaces/S1/messages/T1.CARD",
                    "thread": {"name": "spaces/S1/threads/T1"},
                },
                "isDialogEvent": False,
            },
            invokedFunction="card_action",
            parameters={"token": "tok-q", "action_id": PICKS_ACTION, "handle": "A7"},
            formInputs={"q1_options": {"stringInputs": {"value": ["2", "3"]}}},
        )

        assert await adapter.consumer._handle_interaction_event(event, "evt-1")

        (press,) = pressed
        assert press.action_id == PICKS_ACTION
        assert press.value == "tok-q"
        assert press.picked == ["2", "3"]
        assert press.sender_id == "users/1085"
        assert press.sender_display_name == "Ana"
        assert press.message_ref == "spaces/S1/messages/T1.CARD"

    @pytest.mark.asyncio
    async def test_a_submitted_form_is_read_from_the_common_event_object(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        heard: list[InboundMessage] = []

        async def on_message(message: InboundMessage) -> None:
            heard.append(message)

        adapter.consumer.set_callbacks(on_message=on_message)
        event = _add_on(
            "buttonClickedPayload",
            {"message": {"name": "spaces/S1/messages/T1.CARD"}},
            parameters={"token": "tok-q", "action_id": FORM_ACTION, "handle": "A7"},
            formInputs={"q1_text": {"stringInputs": {"value": ["staging"]}}},
        )

        assert await adapter.consumer._handle_interaction_event(event, "evt-1")

        assert [m.content for m in heard] == ['A7 q1="staging"']

    @pytest.mark.asyncio
    async def test_a_slash_command_runs_with_what_was_typed_after_it(self) -> None:
        adapter = GoogleChatAdapter(_make_config(slash_command_map=None))
        commands: list[InboundCommand] = []

        async def on_command(command: InboundCommand) -> None:
            commands.append(command)

        adapter.consumer.set_callbacks(on_command=on_command)
        event = _add_on(
            "appCommandPayload",
            {
                "appCommandMetadata": {
                    "appCommandId": "1",
                    "appCommandType": "SLASH_COMMAND",
                },
                "message": {
                    "name": "spaces/S1/messages/M2.M2",
                    "sender": _ADD_ON_USER,
                    "text": "/invite-agent @scout",
                    "argumentText": " @scout",
                    "thread": {"name": "spaces/S1/threads/M2"},
                    "annotations": [
                        {
                            "type": "SLASH_COMMAND",
                            "startIndex": 0,
                            "length": 13,
                            "slashCommand": {
                                "bot": {"name": "users/999", "type": "BOT"},
                                "type": "INVOKE",
                                "commandName": "/invite-agent",
                                "commandId": "1",
                            },
                        }
                    ],
                },
            },
        )

        assert await adapter.consumer._handle_interaction_event(event, "evt-1")

        (command,) = commands
        assert command.command == "invite-agent"
        assert command.args == "@scout"
        assert command.sender_id == "users/1085"
        assert command.reply_ref == "users/1085"
        assert command.channel_type == "channel_private"

    @pytest.mark.asyncio
    async def test_a_quick_command_runs_by_its_id(self) -> None:
        adapter = GoogleChatAdapter(_make_config(slash_command_map={"3": "help"}))
        commands: list[InboundCommand] = []

        async def on_command(command: InboundCommand) -> None:
            commands.append(command)

        adapter.consumer.set_callbacks(on_command=on_command)
        event = _add_on(
            "appCommandPayload",
            {
                "appCommandMetadata": {
                    "appCommandId": "3",
                    "appCommandType": "QUICK_COMMAND",
                }
            },
        )

        assert await adapter.consumer._handle_interaction_event(event, "evt-1")

        (command,) = commands
        assert command.command == "help"
        assert command.args == ""
        assert command.sender_name == "Ana"


_SIGN_IN = {
    "user_client_id": "client-id.apps.googleusercontent.com",
    "user_client_secret": "client-secret",
    "user_refresh_token": "refresh-token",
}


def _signed_in_client(responses: list[httpx.Response]) -> GoogleChatClient:
    """A client holding a person's sign-in, answered with `responses`."""
    client = _answering(responses)
    client.auth_manager.has_user_oauth = True
    client.auth_manager.get_user_token = AsyncMock(return_value="user-token")
    return client


class TestSpacesMadeFromSwitch:
    def test_creation_needs_the_optional_sign_in_step(self) -> None:
        assert GoogleChatAdapter.supports_channel_creation is True
        blocker = GoogleChatAdapter.channel_creation_blocker(
            {"project_id": "p", "user_client_id": "id", "user_client_secret": "s"}
        )
        assert blocker is not None
        assert "optional sign-in step" in blocker
        for scope in ("chat.spaces.create", "chat.memberships.app", "chat.memberships"):
            assert scope in blocker
        assert GoogleChatAdapter.channel_creation_blocker(_SIGN_IN) is None

    @pytest.mark.asyncio
    async def test_without_a_sign_in_no_space_is_created_and_nobody_is_added(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.create_space = AsyncMock()
        adapter.client.add_member = AsyncMock()

        with pytest.raises(ChannelCreationUnsupported, match="optional sign-in step"):
            await adapter.create_channel("Launch", "Plans")
        assert await adapter.add_users_to_channel(
            "spaces/S1", ["Ana"], ["users/1"]
        ) == ["users/1"]
        adapter.client.create_space.assert_not_called()
        adapter.client.add_member.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("channel_type", "discoverable"),
        [("channel_public", True), ("channel_private", False)],
    )
    async def test_a_space_is_created_joined_by_the_app_and_subscribed(
        self, channel_type: ChannelType, discoverable: bool
    ) -> None:
        adapter = GoogleChatAdapter(_make_config(**_SIGN_IN))
        adapter.client.create_space = AsyncMock(
            return_value={
                "name": "spaces/NEW",
                "spaceType": "SPACE",
                "displayName": "Launch",
            }
        )
        adapter.client.add_member = AsyncMock(return_value={})
        adapter.workspace_events_mgr.ensure_space_subscription = AsyncMock()

        created = await adapter.create_channel(
            "Launch", "Plans", channel_type=channel_type
        )

        assert (created.id, created.name, created.setup_note) == (
            "spaces/NEW",
            "Launch",
            None,
        )
        adapter.client.create_space.assert_awaited_once_with(
            "Launch", "Plans", discoverable=discoverable
        )
        adapter.client.add_member.assert_awaited_once_with(
            "spaces/NEW", "users/app", app=True
        )
        adapter.workspace_events_mgr.ensure_space_subscription.assert_awaited_once_with(
            "spaces/NEW"
        )
        assert await adapter.get_channel_type("spaces/NEW") == channel_type

    @pytest.mark.asyncio
    async def test_a_taken_name_is_tried_again_with_a_number(self) -> None:
        adapter = GoogleChatAdapter(_make_config(**_SIGN_IN))
        adapter.client.create_space = AsyncMock(
            side_effect=[
                GoogleChatRefused("taken", status=409, code="ALREADY_EXISTS"),
                {"name": "spaces/NEW", "displayName": "Launch 2"},
            ]
        )
        adapter.client.add_member = AsyncMock(return_value={})
        adapter.workspace_events_mgr.ensure_space_subscription = AsyncMock()

        created = await adapter.create_channel("Launch", "")

        assert created.name == "Launch 2"
        assert [
            call.args[0] for call in adapter.client.create_space.await_args_list
        ] == [
            "Launch",
            "Launch 2",
        ]

    @pytest.mark.asyncio
    async def test_a_refused_space_says_what_google_said(self) -> None:
        adapter = GoogleChatAdapter(_make_config(**_SIGN_IN))
        adapter.client.create_space = AsyncMock(
            side_effect=GoogleChatRefused(
                "PERMISSION_DENIED (HTTP 403): Request had insufficient "
                "authentication scopes.",
                status=403,
            )
        )

        with pytest.raises(BridgeOperationError, match="insufficient"):
            await adapter.create_channel("Launch", "")

        adapter.client.create_space = AsyncMock(
            side_effect=BridgeCredentialError("Google OAuth rejected the token")
        )
        with pytest.raises(BridgeOperationError, match="sign-in"):
            await adapter.create_channel("Launch", "")

    @pytest.mark.asyncio
    async def test_only_named_spaces_are_created(self) -> None:
        adapter = GoogleChatAdapter(_make_config(**_SIGN_IN))
        adapter.client.create_space = AsyncMock()

        with pytest.raises(ChannelCreationUnsupported, match="named spaces"):
            await adapter.create_channel("Launch", "", channel_type="group")
        adapter.client.create_space.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_space_the_app_could_not_join_says_how_to_add_it(self) -> None:
        adapter = GoogleChatAdapter(_make_config(**_SIGN_IN))
        adapter.client.create_space = AsyncMock(
            return_value={"name": "spaces/NEW", "displayName": "Launch"}
        )
        adapter.client.add_member = AsyncMock(
            side_effect=GoogleChatRefused("PERMISSION_DENIED", status=403)
        )
        adapter.workspace_events_mgr.ensure_space_subscription = AsyncMock()

        created = await adapter.create_channel("Launch", "")

        assert created.id == "spaces/NEW"
        assert created.setup_note is not None
        assert "Add apps" in created.setup_note
        assert "PERMISSION_DENIED" in created.setup_note
        adapter.workspace_events_mgr.ensure_space_subscription.assert_not_called()

    @pytest.mark.asyncio
    async def test_people_are_added_and_those_google_refuses_are_handed_back(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config(**_SIGN_IN))

        async def add_member(space: str, member: str, *, app: bool) -> dict[str, Any]:
            assert space == "spaces/S1" and app is False
            if member == "users/2":
                raise GoogleChatRefused("already in", status=409)
            if member == "users/3":
                raise GoogleChatRefused("not allowed", status=403)
            if member == "users/4":
                raise BridgeOperationError("Network error")
            return {"name": f"spaces/S1/members/{member[6:]}", "state": "INVITED"}

        adapter.client.add_member = AsyncMock(side_effect=add_member)

        left_out = await adapter.add_users_to_channel(
            "spaces/S1",
            ["Ana", "Bruno", "Carla", "Dinis"],
            ["users/1", "users/2", "users/3", "users/4"],
        )

        assert left_out == ["users/3", "users/4"]
        assert adapter.client.add_member.await_count == 4

    @pytest.mark.asyncio
    async def test_the_calls_are_made_as_the_person_in_google_s_shapes(self) -> None:
        client = _signed_in_client(
            [
                httpx.Response(
                    200, json={"name": "spaces/NEW", "displayName": "Launch"}
                ),
                httpx.Response(200, json={"name": "spaces/NEW/members/app"}),
                httpx.Response(200, json={"name": "spaces/NEW/members/1"}),
                httpx.Response(200, json={"name": "spaces/P", "displayName": "Quiet"}),
            ]
        )

        await client.create_space("Launch", "Plans", discoverable=True)
        await client.add_member("spaces/NEW", "users/app", app=True)
        await client.add_member("spaces/NEW", "users/1", app=False)
        await client.create_space("Quiet", "", discoverable=False)

        calls = client._http_client.request.await_args_list
        assert [(c.args[0], c.args[1].removeprefix(CHAT_API_BASE)) for c in calls] == [
            ("POST", "/spaces"),
            ("POST", "/spaces/NEW/members"),
            ("POST", "/spaces/NEW/members"),
            ("POST", "/spaces"),
        ]
        assert [c.kwargs["json"] for c in calls] == [
            {
                "spaceType": "SPACE",
                "displayName": "Launch",
                "spaceDetails": {"description": "Plans"},
                "accessSettings": {"audience": "audiences/default"},
            },
            {"member": {"name": "users/app", "type": "BOT"}},
            {"member": {"name": "users/1", "type": "HUMAN"}},
            {"spaceType": "SPACE", "displayName": "Quiet"},
        ]
        assert all(
            c.kwargs["headers"]["Authorization"] == "Bearer user-token" for c in calls
        )

    @pytest.mark.asyncio
    async def test_a_call_as_a_person_is_never_made_as_the_app(self) -> None:
        client = _answering([])
        client.auth_manager.has_user_oauth = False

        with pytest.raises(BridgeCredentialError, match="no person's sign-in"):
            await client.create_space("Launch", "", discoverable=False)
        client._http_client.request.assert_not_called()

"""What Google Chat is sent beyond an agent's message: a notice for one
person, a direct prompt, Markdown as Chat draws it, links and hints."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from switch_core.bridges.collaboration.adapter import PrivateNoticeRefused
from switch_core.bridges.collaboration.google_chat.adapter import (
    GoogleChatAdapter,
    GoogleChatConnectionConfig,
)
from switch_core.bridges.collaboration.google_chat.client import GoogleChatRefused
from switch_core.bridges.collaboration.models import (
    BridgeCredentialError,
    ChannelCreationUnsupported,
    DirectMessageUnavailable,
    DirectPrompt,
    InboundCommand,
)

from .test_google_chat_adapter import _answering, _google_error, _make_config


def _sent(adapter: GoogleChatAdapter) -> list[dict[str, Any]]:
    """The JSON body of each call the adapter's faked HTTP client received."""
    calls = adapter.client._http_client.request.call_args_list  # type: ignore[attr-defined]
    return [call.kwargs["json"] for call in calls]


def _adapter_answering(responses: list[httpx.Response]) -> GoogleChatAdapter:
    adapter = GoogleChatAdapter(_make_config())
    adapter.client = _answering(responses)
    return adapter


_POSTED = {"name": "spaces/S1/messages/N.N"}


def _slash_command(*, root_id: str | None) -> InboundCommand:
    """A slash command as the consumer reports one: no post to thread under,
    and its sender named as the one to answer."""
    return InboundCommand(
        channel_id="spaces/S1",
        channel_type="channel_public",
        sender_id="users/U1",
        sender_name="Alice",
        command="invite-agent",
        args="scout",
        root_id=root_id,
        reply_ref="users/U1",
    )


class TestGoogleChatPrivateNotices:
    def test_a_notice_for_one_person_is_shown_to_them_alone(self) -> None:
        assert GoogleChatAdapter.private_notice_delivery == "ephemeral"

    @pytest.mark.asyncio
    async def test_a_private_notice_names_its_one_viewer_and_sits_in_the_thread(
        self,
    ) -> None:
        adapter = _adapter_answering([httpx.Response(200, json=_POSTED)])

        await adapter.notify_privately(
            channel_id="spaces/S1",
            channel_name="Eng",
            user_id="users/U1",
            content="Your message was **blocked**.",
            thread_root_id="spaces/S1/messages/T.T",
        )

        assert _sent(adapter) == [
            {
                "text": "Your message was **blocked**.",
                "markupSyntax": "MARKUP_SYNTAX_MARKDOWN",
                "thread": {"name": "spaces/S1/threads/T"},
                "privateMessageViewer": {"name": "users/U1"},
            }
        ]

    @pytest.mark.asyncio
    async def test_a_private_notice_google_will_not_thread_goes_to_the_top_of_the_space(
        self,
    ) -> None:
        adapter = _adapter_answering(
            [
                _google_error(400, "INVALID_ARGUMENT"),
                httpx.Response(200, json=_POSTED),
            ]
        )

        await adapter.notify_privately(
            channel_id="spaces/S1",
            channel_name=None,
            user_id="users/U1",
            content="blocked",
            thread_root_id="spaces/S1/messages/T.T",
        )

        assert _sent(adapter)[1] == {
            "text": "blocked",
            "markupSyntax": "MARKUP_SYNTAX_MARKDOWN",
            "privateMessageViewer": {"name": "users/U1"},
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 403, 404])
    async def test_a_private_notice_google_declines_is_handed_back_as_refused(
        self, status: int
    ) -> None:
        adapter = _adapter_answering([_google_error(status, "NO")])

        with pytest.raises(PrivateNoticeRefused):
            await adapter.notify_privately(
                channel_id="spaces/S1",
                channel_name=None,
                user_id="users/U1",
                content="blocked",
                thread_root_id=None,
            )

    @pytest.mark.asyncio
    async def test_a_private_notice_that_failed_is_not_called_a_refusal(self) -> None:
        adapter = _adapter_answering([_google_error(503, "UNAVAILABLE")])

        with pytest.raises(GoogleChatRefused):
            await adapter.notify_privately(
                channel_id="spaces/S1",
                channel_name=None,
                user_id="users/U1",
                content="blocked",
                thread_root_id=None,
            )

    @pytest.mark.asyncio
    async def test_nobody_to_show_a_private_notice_to_is_a_refusal(self) -> None:
        adapter = _adapter_answering([])

        with pytest.raises(PrivateNoticeRefused):
            await adapter.notify_privately(
                channel_id="spaces/S1",
                channel_name=None,
                user_id="",
                content="blocked",
                thread_root_id=None,
            )

    @pytest.mark.asyncio
    async def test_a_command_in_a_space_is_answered_to_its_sender_alone(self) -> None:
        adapter = _adapter_answering([httpx.Response(200, json=_POSTED)])

        await adapter.answer_command(
            InboundCommand(
                channel_id="spaces/S1",
                channel_type="channel_public",
                sender_id="users/U1",
                sender_name="Alice",
                command="link",
                args="",
                message_ref="spaces/S1/messages/C.C",
            ),
            "Linked.",
        )

        assert _sent(adapter) == [
            {
                "text": "Linked.",
                "markupSyntax": "MARKUP_SYNTAX_MARKDOWN",
                "privateMessageViewer": {"name": "users/U1"},
            }
        ]

    @pytest.mark.asyncio
    async def test_a_slash_command_is_answered_privately_at_the_top_of_the_space(
        self,
    ) -> None:
        adapter = _adapter_answering([httpx.Response(200, json=_POSTED)])

        await adapter.answer_command(_slash_command(root_id=None), "**Scout** joined.")

        assert _sent(adapter) == [
            {
                "text": "**Scout** joined.",
                "markupSyntax": "MARKUP_SYNTAX_MARKDOWN",
                "privateMessageViewer": {"name": "users/U1"},
            }
        ]

    @pytest.mark.asyncio
    async def test_a_slash_command_run_in_a_thread_is_answered_privately_there(
        self,
    ) -> None:
        adapter = _adapter_answering([httpx.Response(200, json=_POSTED)])

        await adapter.answer_command(
            _slash_command(root_id="spaces/S1/messages/T.T"), "Done."
        )

        assert _sent(adapter) == [
            {
                "text": "Done.",
                "markupSyntax": "MARKUP_SYNTAX_MARKDOWN",
                "thread": {"name": "spaces/S1/threads/T"},
                "privateMessageViewer": {"name": "users/U1"},
            }
        ]

    @pytest.mark.asyncio
    async def test_a_slash_command_google_will_not_answer_privately_is_answered_in_the_space(
        self,
    ) -> None:
        adapter = _adapter_answering(
            [_google_error(403, "PERMISSION_DENIED"), httpx.Response(200, json=_POSTED)]
        )

        await adapter.answer_command(_slash_command(root_id=None), "Done.")

        assert _sent(adapter)[1] == {
            "text": "**Switch**: Done.",
            "markupSyntax": "MARKUP_SYNTAX_MARKDOWN",
        }

    @pytest.mark.asyncio
    async def test_a_slash_command_in_a_direct_chat_is_answered_plainly(self) -> None:
        adapter = _adapter_answering([httpx.Response(200, json=_POSTED)])
        command = _slash_command(root_id=None).model_copy(
            update={"channel_type": "direct"}
        )

        await adapter.answer_command(command, "Done.")

        assert _sent(adapter) == [
            {"text": "**Switch**: Done.", "markupSyntax": "MARKUP_SYNTAX_MARKDOWN"}
        ]

    @pytest.mark.asyncio
    async def test_an_answer_that_did_not_land_is_told_to_the_person_alone(
        self,
    ) -> None:
        adapter = _adapter_answering([httpx.Response(200, json=_POSTED)])

        await adapter.tell_actor(
            "spaces/S1",
            "users/U1",
            "Alice",
            "spaces/S1/messages/T.T",
            "That request was already answered.",
        )

        assert _sent(adapter) == [
            {
                "text": "That request was already answered.",
                "markupSyntax": "MARKUP_SYNTAX_MARKDOWN",
                "thread": {"name": "spaces/S1/threads/T"},
                "privateMessageViewer": {"name": "users/U1"},
            }
        ]

    @pytest.mark.asyncio
    async def test_an_answer_that_did_not_land_is_said_in_the_thread_when_privacy_fails(
        self,
    ) -> None:
        adapter = _adapter_answering(
            [
                _google_error(403, "PERMISSION_DENIED"),
                httpx.Response(200, json=_POSTED),
            ]
        )

        await adapter.tell_actor(
            "spaces/S1", "users/U1", "Alice", "spaces/S1/messages/T.T", "Too late."
        )

        in_thread = _sent(adapter)[1]
        assert "privateMessageViewer" not in in_thread
        assert in_thread["text"].endswith("Alice: Too late.")

    @pytest.mark.asyncio
    async def test_telling_someone_their_answer_did_not_land_never_raises(self) -> None:
        adapter = _adapter_answering(
            [_google_error(503, "UNAVAILABLE"), _google_error(503, "UNAVAILABLE")]
        )

        await adapter.tell_actor(
            "spaces/S1", "users/U1", "Alice", "spaces/S1/messages/T.T", "Too late."
        )


_DM = {"name": "spaces/DM1", "spaceType": "DIRECT_MESSAGE", "singleUserBotDm": True}
_PROMPT = DirectPrompt(
    text="Is this **you**? Tap the number Switch shows.",
    token="tok-1",
    labels=("17", "42", "Not me"),
)


class TestGoogleChatDirectMessages:
    @pytest.mark.asyncio
    async def test_a_direct_room_cannot_be_created_from_switch(self) -> None:
        """An app can find a direct chat and never open one, and room creation
        reaches no hook that could bind a chat that already exists."""
        adapter = _adapter_answering([])

        with pytest.raises(ChannelCreationUnsupported, match="initiated by the user"):
            await adapter.create_dm_channel(
                agent_name="scout", user_name="alice", user_external_id="users/U1"
            )

        adapter.client._http_client.request.assert_not_called()  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_a_direct_prompt_is_posted_with_a_button_per_label(self) -> None:
        adapter = _adapter_answering(
            [
                httpx.Response(200, json=_DM),
                httpx.Response(200, json={"name": "spaces/DM1/messages/P.P"}),
            ]
        )

        ref = await adapter.send_direct_prompt("users/U1", _PROMPT)

        assert ref == "spaces/DM1/messages/P.P"
        body = _sent(adapter)[1]
        assert body["text"] == "Is this **you**? Tap the number Switch shows."
        buttons = body["cardsV2"][0]["card"]["sections"][0]["widgets"][0]["buttonList"][
            "buttons"
        ]
        assert [b["text"] for b in buttons] == ["17", "42", "Not me"]
        # A press comes back as a card's does: the token and the position.
        assert [b["onClick"]["action"] for b in buttons] == [
            {
                "function": "card_action",
                "parameters": [
                    {"key": "token", "value": "tok-1"},
                    {"key": "action_id", "value": f"switch:request-option:{position}"},
                ],
            }
            for position in (1, 2, 3)
        ]

    @pytest.mark.asyncio
    async def test_a_direct_prompt_to_someone_with_no_chat_with_the_app_says_how(
        self,
    ) -> None:
        adapter = _adapter_answering([_google_error(404, "NOT_FOUND")])

        with pytest.raises(DirectMessageUnavailable) as raised:
            await adapter.send_direct_prompt("users/U1", _PROMPT)

        assert "open a chat with the Switch app in Google Chat" in str(raised.value)
        assert "use the code instead" in str(raised.value)

    @pytest.mark.asyncio
    async def test_a_direct_prompt_google_refuses_is_unavailable_not_an_error(
        self,
    ) -> None:
        adapter = _adapter_answering(
            [httpx.Response(200, json=_DM), _google_error(403, "PERMISSION_DENIED")]
        )

        with pytest.raises(DirectMessageUnavailable, match="use the code instead"):
            await adapter.send_direct_prompt("users/U1", _PROMPT)

    @pytest.mark.asyncio
    async def test_an_answered_prompt_loses_its_buttons(self) -> None:
        adapter = _adapter_answering([httpx.Response(200, json={})])

        await adapter.settle_direct_prompt(
            "spaces/DM1/messages/P.P", "Linked to **alice**."
        )

        request = adapter.client._http_client.request.call_args  # type: ignore[attr-defined]
        assert request.args[0] == "PATCH"
        assert request.kwargs["params"] == {"updateMask": "text,cardsV2"}
        assert request.kwargs["json"] == {
            "text": "Linked to **alice**.",
            "markupSyntax": "MARKUP_SYNTAX_MARKDOWN",
            "cardsV2": [],
        }

    @pytest.mark.asyncio
    async def test_a_prompt_that_cannot_be_replaced_does_not_raise(self) -> None:
        adapter = _adapter_answering([_google_error(404, "NOT_FOUND")])

        await adapter.settle_direct_prompt("spaces/DM1/messages/P.P", "Linked.")

    def test_a_prompt_links_to_the_chat_it_was_sent_in(self) -> None:
        adapter = GoogleChatAdapter(_make_config())

        assert (
            adapter.direct_prompt_link("spaces/DM1/messages/P.P")
            == "https://chat.google.com/dm/DM1"
        )
        assert adapter.direct_prompt_link("not-a-message") is None

    def test_prompts_need_somewhere_for_a_press_to_go(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        assert "use the code instead" in (adapter.direct_prompt_unavailable() or "")

        adapter.set_interaction_handler(AsyncMock())
        assert adapter.direct_prompt_unavailable() is None


class TestGoogleChatMarkdown:
    @pytest.mark.parametrize(
        "markdown",
        [
            "*italic* and **bold** and ***both***",
            "# Title\n\n### Results for *today*\n\nBody",
            "~~gone~~ [docs](https://x.test/a)",
            "- first\n- second with *stress*\n\n1. one\n2. two",
            "`*not italic*` and snake_case_name and 2 * 3 * 4 = 24",
            "```python\n# not a heading\n*x*\n| a | b |\n|---|---|\n```",
            "| Name | Role |\n|:-----|-----:|\n| **Alice** | `admin` |\n| Bob | Dev |",
        ],
    )
    def test_markdown_is_sent_as_written_for_google_chat_to_draw(
        self, markdown: str
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())

        assert adapter.translate_outbound(markdown) == markdown

    def test_a_mention_written_into_markdown_reaches_nobody(self) -> None:
        adapter = GoogleChatAdapter(_make_config())

        assert (
            adapter.translate_outbound("**Heads up** <users/all> and <users/123>")
            == "**Heads up** <\u200busers/all> and <\u200busers/123>"
        )

    def test_a_name_cannot_forge_a_link_or_a_mention_in_markdown(self) -> None:
        adapter = GoogleChatAdapter(_make_config())

        assert (
            adapter.escape_label_for_body("[pay](https://x.test) <users/all> @all")
            == "[pay]\u200b(https://x.test) <\u200busers/all> @\u200ball"
        )

    @pytest.mark.asyncio
    async def test_every_text_posted_says_it_is_markdown(self) -> None:
        adapter = _adapter_answering([httpx.Response(200, json=_POSTED)])

        await adapter.client.create_message("spaces/S1", text="# Title")

        assert _sent(adapter) == [
            {"text": "# Title", "markupSyntax": "MARKUP_SYNTAX_MARKDOWN"}
        ]

    @pytest.mark.asyncio
    async def test_every_text_edit_says_it_is_markdown(self) -> None:
        adapter = _adapter_answering([httpx.Response(200, json=_POSTED)])

        await adapter.update_message("spaces/S1", "spaces/S1/messages/N.N", "**new**")

        request = adapter.client._http_client.request.call_args  # type: ignore[attr-defined]
        assert request.kwargs["params"] == {"updateMask": "text"}
        assert request.kwargs["json"] == {
            "text": "**new**",
            "markupSyntax": "MARKUP_SYNTAX_MARKDOWN",
        }

    @pytest.mark.asyncio
    async def test_a_card_with_no_words_states_no_markup(self) -> None:
        adapter = _adapter_answering([httpx.Response(200, json=_POSTED)])

        await adapter.client.create_message("spaces/S1", cards_v2=[{"cardId": "c"}])

        assert _sent(adapter) == [{"cardsV2": [{"cardId": "c"}]}]


class TestGoogleChatLinksAndHints:
    @pytest.mark.asyncio
    async def test_a_space_and_a_direct_chat_open_at_their_own_addresses(self) -> None:
        adapter = GoogleChatAdapter(_make_config())

        async def get_space(space: str) -> dict[str, Any]:
            kind = "DIRECT_MESSAGE" if space == "spaces/DM1" else "SPACE"
            return {"name": space, "spaceType": kind}

        adapter.client.get_space = AsyncMock(side_effect=get_space)

        assert (
            await adapter.channel_deeplink("spaces/AAA")
            == "https://chat.google.com/room/AAA"
        )
        assert (
            await adapter.channel_web_url("spaces/DM1")
            == "https://chat.google.com/dm/DM1"
        )
        assert await adapter.home_deeplink() == "https://chat.google.com/"

    @pytest.mark.asyncio
    async def test_a_space_google_will_not_describe_still_gets_a_link(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.get_space = AsyncMock(
            side_effect=GoogleChatRefused("no", status=403)
        )

        assert (
            await adapter.channel_deeplink("spaces/AAA")
            == "https://chat.google.com/room/AAA"
        )

    def test_the_no_agents_notice_offers_the_slash_command(self) -> None:
        hint = GoogleChatAdapter(_make_config()).slash_invite_hint("spaces/S1")

        assert hint is not None and "`/invite-agent @agent-name`" in hint

    def test_errors_are_counted_by_what_google_answered(self) -> None:
        def kind(status: int) -> str | None:
            return GoogleChatAdapter.classify_error(
                GoogleChatRefused("no", status=status)
            )

        assert kind(403) == "forbidden"
        assert kind(404) == "not_found"
        assert kind(429) == "rate_limited"
        assert kind(503) == "platform_error"
        assert kind(400) is None
        assert GoogleChatAdapter.classify_error(BridgeCredentialError("no")) is None
        assert GoogleChatAdapter.classify_error(RuntimeError("?")) is None


class TestGoogleChatSlashCommandMapField:
    @pytest.mark.parametrize(
        ("typed", "parsed"),
        [
            ("1=invite-agent, 2=help", {"1": "invite-agent", "2": "help"}),
            ("1: /invite-agent\n2: help\n", {"1": "invite-agent", "2": "help"}),
            ('{"1": "invite-agent", "2": "/help"}', {"1": "invite-agent", "2": "help"}),
            ("", None),
            ("   ", None),
        ],
    )
    def test_the_map_can_be_typed_into_a_text_field(
        self, typed: str, parsed: dict[str, str] | None
    ) -> None:
        assert _make_config(slash_command_map=typed).slash_command_map == parsed

    def test_a_map_given_as_an_object_is_kept(self) -> None:
        assert _make_config(slash_command_map={"1": "help"}).slash_command_map == {
            "1": "help"
        }
        assert _make_config(slash_command_map=None).slash_command_map is None

    @pytest.mark.parametrize(
        "typed", ["invite-agent", "1=", "=help", "[1, 2]", "1=a=b"]
    )
    def test_a_map_that_cannot_be_read_says_how_to_write_one(self, typed: str) -> None:
        with pytest.raises(ValueError, match="1=invite-agent, 2=help"):
            _make_config(slash_command_map=typed)

    def test_a_topic_given_by_name_is_sent_to_google_by_its_full_path(self) -> None:
        full = "projects/test-project-123/topics/switch-chat-topic"

        assert _make_config(topic_id="switch-chat-topic").topic_path == full
        assert _make_config(topic_id=full).topic_path == full
        assert _make_config(topic_id=None).topic_path is None

    def test_the_form_is_told_the_field_takes_text(self) -> None:
        schema = GoogleChatConnectionConfig.model_json_schema()
        described = schema["properties"]["slash_command_map"]["description"]

        assert "1=invite-agent, 2=help" in described


class TestGoogleChatLineBreaks:
    """Google Chat's Markdown joins lines one newline apart into a paragraph."""

    def test_lines_of_running_text_stay_on_their_own_lines(self) -> None:
        from switch_core.bridges.collaboration.google_chat.formatting import (
            keep_line_breaks,
        )

        assert keep_line_breaks("one\ntwo\n\nthree\n• a\n• b") == (
            "one  \ntwo\n\nthree  \n• a  \n• b"
        )

    def test_code_and_tables_are_left_as_written(self) -> None:
        from switch_core.bridges.collaboration.google_chat.formatting import (
            keep_line_breaks,
        )

        text = "intro\n```py\na = 1\nb = 2\n```\n| a | b |\n|---|---|\n| 1 | 2 |\nafter"
        assert keep_line_breaks(text) == text.replace("intro\n", "intro\n")

    def test_a_break_already_kept_is_not_doubled(self) -> None:
        from switch_core.bridges.collaboration.google_chat.formatting import (
            keep_line_breaks,
        )

        assert keep_line_breaks("one  \ntwo") == "one  \ntwo"
        assert keep_line_breaks(keep_line_breaks("one\ntwo")) == "one  \ntwo"

    @pytest.mark.asyncio
    async def test_many_short_lines_go_out_within_googles_size_limit(self) -> None:
        """Keeping a break adds two bytes a line. Added after the message was
        split, 2,300 short lines measured at 29,899 bytes went out as 34,497,
        past the 32,000 Google takes, and Google refused the whole message."""
        lines = ["x" * 12] * 2300
        adapter = _adapter_answering(
            [httpx.Response(200, json=_POSTED), httpx.Response(200, json=_POSTED)]
        )

        await adapter.send_message("spaces/S1", "scout", "\n".join(lines))

        texts = [body["text"] for body in _sent(adapter)]
        assert len(texts) == 2
        assert all(len(text.encode("utf-8")) <= 30_000 for text in texts)
        assert "".join(texts).count("x" * 12) == 2300
        # Every line but the last still ends in a hard break.
        assert "".join(texts).count("x  \n") == 2299

    def test_a_message_is_split_after_its_line_breaks_are_kept(self) -> None:
        from switch_core.bridges.collaboration.google_chat.formatting import (
            MAX_CHAT_MESSAGE_BYTES,
            keep_line_breaks,
            message_chunks,
        )

        text = "\n".join(["x" * 12] * 2300)
        assert len(text.encode("utf-8")) < MAX_CHAT_MESSAGE_BYTES

        chunks = message_chunks(text)

        assert len(chunks) == 2
        assert all(len(c.encode("utf-8")) <= MAX_CHAT_MESSAGE_BYTES for c in chunks)
        assert "".join(chunks) == keep_line_breaks(text)

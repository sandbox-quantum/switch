"""What Google puts on the wire, and what the bridge does when a call's
outcome is refused, throttled or unknown: Pub/Sub envelopes, long-running
subscription operations, cards, threads and edits out of order."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from switch_core.bridges.collaboration.adapter import (
    RequestCard,
    RichContentFailed,
    RichContentThrottled,
    ThreadUnavailable,
    TurnActivity,
)
from switch_core.bridges.collaboration.google_chat import client as client_module
from switch_core.bridges.collaboration.google_chat.adapter import GoogleChatAdapter
from switch_core.bridges.collaboration.google_chat.client import GoogleChatRefused
from switch_core.bridges.collaboration.google_chat.formatting import (
    markdown_to_google_chat,
)
from switch_core.bridges.collaboration.models import (
    BridgeOperationError,
    InboundMessage,
)
from switch_core.bridges.collaboration.session.renderers import RequestReference
from switch_core.sessions.contract import (
    ApprovalContent,
    ApprovalOption,
    Item,
    Question,
    QuestionsContent,
    SnapshotRequest,
    TurnUpsert,
)

from .agent_senders import every_sender_an_agent
from .test_google_chat_adapter import (
    TEST_TOPIC_PATH,
    _answering,
    _deliver_pubsub,
    _make_config,
    _operation,
    _pubsub_cloud_event,
    _subscription,
)

MESSAGE_EVENT = "google.workspace.chat.message.v1"
MEMBERSHIP_EVENT = "google.workspace.chat.membership.v1"

_USER_OAUTH = {
    "user_client_id": "id",
    "user_client_secret": "secret",
    "user_refresh_token": "refresh",
}


def _approval(detail: str, *, title: str = "Run shell command?") -> RequestCard:
    request = SnapshotRequest(
        request_id="req-1",
        turn_id="turn-1",
        revision=1,
        state="open",
        content=ApprovalContent(
            kind="approval",
            title=title,
            detail=detail,
            options=[
                ApprovalOption(option_id="allow", label="Allow", decision="accept"),
                ApprovalOption(option_id="deny", label="Deny", decision="decline"),
            ],
        ),
        expires_at=None,
        result=None,
        decided_by=None,
    )
    return RequestCard(
        request=request, reference=RequestReference(token="tok", handle="a1")
    )


def _paragraphs(card: dict[str, Any]) -> list[str]:
    return [
        widget["textParagraph"]["text"]
        for section in card["card"]["sections"]
        for widget in section["widgets"]
        if "textParagraph" in widget
    ]


def _human(name: str, text: str, **more: Any) -> dict[str, Any]:
    return {
        "name": name,
        "text": text,
        "space": {"name": "spaces/S1", "spaceType": "SPACE"},
        "sender": {"name": "users/1", "displayName": "Alice", "type": "HUMAN"},
        **more,
    }


class TestGoogleChatPubSubEnvelopes:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("envelope", ["binary", "structured"])
    async def test_every_kind_of_event_is_read_from_either_envelope(
        self, envelope: str
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        adapter.client.get_space = AsyncMock(
            return_value={"name": "spaces/S1", "spaceType": "SPACE"}
        )
        joined, left, gone, heard = AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()
        adapter.consumer.set_callbacks(
            on_message=heard,
            on_user_joined=joined,
            on_user_left=left,
            on_space_deleted=gone,
        )
        member = {
            "name": "spaces/S1/members/1",
            "member": {"name": "users/1", "displayName": "Alice", "type": "HUMAN"},
        }

        for ce_type, data in [
            (f"{MEMBERSHIP_EVENT}.created", {"membership": member}),
            (f"{MEMBERSHIP_EVENT}.deleted", {"membership": member}),
            (
                f"{MESSAGE_EVENT}.batchCreated",
                {
                    "messages": [
                        {"message": _human("spaces/S1/messages/A", "one")},
                        {"message": _human("spaces/S1/messages/B", "two")},
                    ]
                },
            ),
            (
                "google.workspace.chat.space.v1.deleted",
                {"space": {"name": "spaces/S1"}},
            ),
        ]:
            assert await _deliver_pubsub(
                adapter, _pubsub_cloud_event(ce_type, data, ce_type, envelope=envelope)
            )

        joined.assert_awaited_once()
        left.assert_awaited_once()
        assert heard.await_count == 2
        gone.assert_awaited_once_with("spaces/S1")

    @pytest.mark.asyncio
    async def test_an_event_of_a_kind_nothing_handles_is_acked(self) -> None:
        adapter = GoogleChatAdapter(_make_config())

        assert await _deliver_pubsub(
            adapter,
            _pubsub_cloud_event(
                "google.workspace.events.subscription.v1.expirationReminder",
                {"subscription": {"name": "subscriptions/1"}},
                "life-1",
            ),
        )

    @pytest.mark.asyncio
    async def test_a_body_that_is_not_an_object_is_acked_and_dropped(self) -> None:
        adapter = GoogleChatAdapter(_make_config())

        assert await _deliver_pubsub(
            adapter, {"data": "WzEsIDJd", "messageId": "list-1", "attributes": {}}
        )


class TestGoogleChatSubscriptionOperations:
    @pytest.mark.asyncio
    async def test_a_subscription_is_read_from_the_operation_that_made_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(client_module.asyncio, "sleep", AsyncMock())
        made = _subscription("subscriptions/sub-1", "spaces/S1")
        client = _answering(
            [
                httpx.Response(200, json={"name": "operations/op-1"}),
                httpx.Response(200, json={"name": "operations/op-1", "done": False}),
                httpx.Response(200, json=_operation(made)),
            ]
        )
        client.auth_manager.get_user_token = AsyncMock(return_value="user-token")  # type: ignore[method-assign]

        assert (
            await client.create_workspace_events_subscription("spaces/S1", "topic")
            == made
        )
        polled = client._http_client.request.call_args_list[1:]  # type: ignore[attr-defined]
        assert [call.args for call in polled] == [
            ("GET", f"{client.workspace_events_api_base}/operations/op-1")
        ] * 2

    @pytest.mark.asyncio
    async def test_an_operation_that_failed_raises_what_google_said(self) -> None:
        client = _answering(
            [
                httpx.Response(
                    200,
                    json={
                        "name": "operations/op-1",
                        "done": True,
                        "error": {"code": 7, "message": "not a member"},
                    },
                )
            ]
        )
        client.auth_manager.get_user_token = AsyncMock(return_value="user-token")  # type: ignore[method-assign]

        with pytest.raises(
            BridgeOperationError, match="PERMISSION_DENIED.*not a member"
        ):
            await client.patch_workspace_events_subscription_ttl("subscriptions/1")

    @pytest.mark.asyncio
    async def test_an_operation_that_never_finishes_is_given_up_on(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(client_module.asyncio, "sleep", AsyncMock())
        unfinished = httpx.Response(200, json={"name": "operations/op-1"})
        client = _answering([unfinished] * (client_module.OPERATION_POLLS + 1))
        client.auth_manager.get_user_token = AsyncMock(return_value="user-token")  # type: ignore[method-assign]

        with pytest.raises(BridgeOperationError, match="had not finished"):
            await client.create_workspace_events_subscription("spaces/S1", "topic")
        assert (
            client._http_client.request.await_count  # type: ignore[attr-defined]
            == client_module.OPERATION_POLLS + 1
        )

    @pytest.mark.asyncio
    async def test_an_operation_s_name_is_never_kept_as_the_subscription_s(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config(**_USER_OAUTH))
        made = _subscription("subscriptions/sub-1", "spaces/S1")
        adapter.client._request = AsyncMock(  # type: ignore[method-assign]
            return_value=httpx.Response(200, json=_operation(made))
        )

        await adapter.workspace_events_mgr.ensure_space_subscription("spaces/S1")

        kept = adapter.workspace_events_mgr.active_subscriptions["spaces/S1"]
        assert kept.subscription_name == "subscriptions/sub-1"

    @pytest.mark.asyncio
    async def test_a_subscription_google_failed_to_make_is_a_failure_to_read_the_space(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config(**_USER_OAUTH))
        adapter.client._request = AsyncMock(  # type: ignore[method-assign]
            return_value=httpx.Response(
                200,
                json={
                    "name": "operations/op-1",
                    "done": True,
                    "error": {"code": 7, "message": "not a member"},
                },
            )
        )

        await adapter.workspace_events_mgr.ensure_space_subscription("spaces/S1")

        assert adapter.workspace_events_mgr.active_subscriptions == {}
        assert "not a member" in (await adapter.attention() or "")


class TestGoogleChatSubscriptionAdoption:
    def _adapter(self) -> GoogleChatAdapter:
        adapter = GoogleChatAdapter(_make_config(**_USER_OAUTH))
        adapter.client.patch_workspace_events_subscription_event_types = AsyncMock()
        return adapter

    @pytest.mark.asyncio
    async def test_a_subscription_for_another_topic_is_not_adopted_or_changed(
        self,
    ) -> None:
        adapter = self._adapter()
        elsewhere = _subscription(
            "subscriptions/other",
            "spaces/S1",
            notificationEndpoint={"pubsubTopic": "projects/p/topics/another"},
            eventTypes=[f"{MESSAGE_EVENT}.created"],
        )
        adapter.client.list_workspace_events_subscriptions = AsyncMock(
            return_value=[elsewhere]
        )
        adapter.client.list_spaces = AsyncMock(return_value=[{"name": "spaces/S1"}])
        adapter.client.create_workspace_events_subscription = AsyncMock(
            side_effect=BridgeOperationError("ALREADY_EXISTS (HTTP 409): exists")
        )

        await adapter.workspace_events_mgr.reconcile_subscriptions()

        adapter.client.create_workspace_events_subscription.assert_awaited_once()
        adapter.client.patch_workspace_events_subscription_event_types.assert_not_called()
        assert adapter.workspace_events_mgr.active_subscriptions == {}
        assert not adapter.workspace_events_mgr.reads_whole_space("spaces/S1")
        said = await adapter.attention() or ""
        assert "projects/p/topics/another" in said
        assert TEST_TOPIC_PATH in said

    @pytest.mark.asyncio
    async def test_a_suspended_subscription_is_reported_not_adopted(self) -> None:
        adapter = self._adapter()
        suspended = _subscription(
            "subscriptions/mine",
            "spaces/S1",
            state="SUSPENDED",
            suspensionReason="USER_SCOPE_REVOKED",
        )
        adapter.client.list_workspace_events_subscriptions = AsyncMock(
            return_value=[suspended]
        )
        adapter.client.list_spaces = AsyncMock(return_value=[{"name": "spaces/S1"}])
        adapter.client.create_workspace_events_subscription = AsyncMock(
            side_effect=BridgeOperationError("ALREADY_EXISTS (HTTP 409): exists")
        )

        await adapter.workspace_events_mgr.reconcile_subscriptions()

        assert adapter.workspace_events_mgr.active_subscriptions == {}
        assert "USER_SCOPE_REVOKED" in (await adapter.attention() or "")

    @pytest.mark.asyncio
    async def test_this_connection_s_own_active_subscription_is_adopted(
        self,
    ) -> None:
        adapter = self._adapter()
        adapter.client.list_workspace_events_subscriptions = AsyncMock(
            return_value=[
                _subscription(
                    "subscriptions/other",
                    "spaces/S1",
                    notificationEndpoint={"pubsubTopic": "projects/p/topics/another"},
                ),
                _subscription("subscriptions/mine", "spaces/S1"),
            ]
        )
        adapter.client.create_workspace_events_subscription = AsyncMock(
            side_effect=BridgeOperationError("ALREADY_EXISTS (HTTP 409): exists")
        )

        await adapter.workspace_events_mgr.ensure_space_subscription("spaces/S1")

        kept = adapter.workspace_events_mgr.active_subscriptions["spaces/S1"]
        assert kept.subscription_name == "subscriptions/mine"
        assert await adapter.attention() is None


class TestGoogleChatRichOutcomes:
    def _adapter(self, outcome: Any) -> GoogleChatAdapter:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.create_message = AsyncMock(side_effect=[outcome])
        adapter.client.patch_message = AsyncMock(side_effect=[outcome])
        return adapter

    @pytest.mark.asyncio
    async def test_a_card_google_refuses_is_a_refusal_with_its_words(self) -> None:
        adapter = self._adapter(GoogleChatRefused("bad card", status=400))

        with pytest.raises(RichContentFailed) as raised:
            await adapter.post_rich("spaces/S1", "Scout", _approval("ls"))

        assert type(raised.value) is RichContentFailed
        assert "ls" in raised.value.text

    @pytest.mark.asyncio
    async def test_a_card_still_throttled_after_the_waits_is_posted_later(
        self,
    ) -> None:
        adapter = self._adapter(
            GoogleChatRefused("slow down", status=429, retry_after=7.0)
        )
        with pytest.raises(RichContentThrottled) as posting:
            await adapter.post_rich("spaces/S1", "Scout", _approval("ls"))
        assert posting.value.retry_after == 7.0

        adapter = self._adapter(GoogleChatRefused("slow down", status=429))
        with pytest.raises(RichContentThrottled) as redrawing:
            await adapter.update_rich(
                "spaces/S1", "Scout", "spaces/S1/messages/C", _approval("ls"), None
            )
        assert redrawing.value.retry_after > 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "unknown",
        [
            BridgeOperationError("Network error calling Google API: timed out"),
            GoogleChatRefused("backend error", status=503),
        ],
    )
    async def test_a_card_whose_outcome_is_unknown_is_not_called_refused(
        self, unknown: Exception
    ) -> None:
        """Google may have posted it: a refusal would have it posted again."""
        adapter = self._adapter(unknown)
        with pytest.raises(type(unknown)) as posting:
            await adapter.post_rich("spaces/S1", "Scout", _approval("ls"))
        assert posting.value is unknown

        adapter = self._adapter(unknown)
        with pytest.raises(type(unknown)) as redrawing:
            await adapter.update_rich(
                "spaces/S1", "Scout", "spaces/S1/messages/C", _approval("ls"), None
            )
        assert redrawing.value is unknown

    @pytest.mark.asyncio
    async def test_a_card_posted_without_a_name_is_not_called_refused(self) -> None:
        adapter = self._adapter({})

        with pytest.raises(BridgeOperationError):
            await adapter.post_rich("spaces/S1", "Scout", _approval("ls"))

    @pytest.mark.asyncio
    async def test_a_card_is_redrawn_under_the_mask_google_documents(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client._request = AsyncMock(  # type: ignore[method-assign]
            return_value=httpx.Response(200, json={})
        )

        await adapter.update_rich(
            "spaces/S1", "Scout", "spaces/S1/messages/C", _approval("ls"), None
        )

        assert adapter.client._request.call_args.kwargs["params"] == {
            "updateMask": "cardsV2"
        }

    def test_fallback_text_is_written_in_google_chat_s_formatting(self) -> None:
        adapter = GoogleChatAdapter(_make_config())

        text = adapter.rich_fallback_text(_approval("rm -rf /tmp/x"))

        assert "**" not in text
        assert text.startswith("*")
        assert "`a1`" in text

    def test_a_literal_holding_a_backtick_is_not_cut_short(self) -> None:
        markup = GoogleChatAdapter(_make_config()).rich_markup()

        assert markup.bold("Working") == "*Working*"
        assert markup.code("ls") == "`ls`"
        assert markup.code("echo `date`") == "```echo `date````"
        assert markup.code("a ``` b") == "a ``` b"


class TestGoogleChatCardThreads:
    def _adapter(self) -> GoogleChatAdapter:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/CARD"}
        )
        return adapter

    @pytest.mark.asyncio
    async def test_a_card_is_posted_in_its_thread_or_not_at_all(self) -> None:
        adapter = self._adapter()

        await adapter.post_rich(
            "spaces/S1", "Scout", _approval("ls"), "spaces/S1/messages/T1.T1"
        )

        sent = adapter.client.create_message.call_args.kwargs
        assert sent["thread_name"] == "spaces/S1/threads/T1"
        assert sent["message_reply_option"] == "REPLY_MESSAGE_OR_FAIL"

    @pytest.mark.asyncio
    async def test_a_thread_google_no_longer_has_is_reported_as_unavailable(
        self,
    ) -> None:
        adapter = self._adapter()
        adapter.client.create_message = AsyncMock(
            side_effect=GoogleChatRefused("no thread", status=404)
        )

        with pytest.raises(ThreadUnavailable):
            await adapter.post_rich(
                "spaces/S1", "Scout", _approval("ls"), "spaces/S1/messages/T1.T1"
            )
        adapter.client.create_message.assert_awaited_once()

        # With no thread asked for, the same answer is about the space.
        with pytest.raises(RichContentFailed) as raised:
            await adapter.post_rich("spaces/S1", "Scout", _approval("ls"))
        assert not isinstance(raised.value, ThreadUnavailable)

    @pytest.mark.asyncio
    async def test_a_root_message_that_is_gone_makes_the_thread_unavailable(
        self,
    ) -> None:
        adapter = self._adapter()
        adapter.client.get_message = AsyncMock(
            side_effect=GoogleChatRefused("gone", status=404)
        )

        with pytest.raises(ThreadUnavailable):
            await adapter.post_rich(
                "spaces/S1", "Scout", _approval("ls"), "spaces/S1/messages/custom"
            )
        adapter.client.create_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_thread_lookup_that_fails_for_now_moves_nothing(self) -> None:
        adapter = self._adapter()
        down = BridgeOperationError("Network error calling Google API: reset")
        adapter.client.get_message = AsyncMock(side_effect=down)

        with pytest.raises(BridgeOperationError) as card:
            await adapter.post_rich(
                "spaces/S1", "Scout", _approval("ls"), "spaces/S1/messages/custom"
            )
        assert card.value is down
        with pytest.raises(BridgeOperationError) as words:
            await adapter.send_message(
                "spaces/S1", "Scout", "hello", "spaces/S1/messages/custom"
            )
        assert words.value is down
        adapter.client.create_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_words_answering_a_message_that_is_gone_go_to_the_top(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        adapter = self._adapter()
        adapter.client.get_message = AsyncMock(
            side_effect=GoogleChatRefused("gone", status=404)
        )

        await adapter.send_message(
            "spaces/S1", "Scout", "hello", "spaces/S1/messages/custom"
        )

        assert adapter.client.create_message.call_args.kwargs["thread_name"] is None
        assert any(
            "top of the space" in r.getMessage() and r.levelname == "WARNING"
            for r in caplog.records
        )


class TestGoogleChatThreadsAsSeen:
    @pytest.mark.asyncio
    async def test_a_reply_is_filed_under_the_root_its_thread_was_seen_to_have(
        self,
    ) -> None:
        """Google does not promise that a thread's first message is named
        after the thread, so a root that was seen is believed over its name."""
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        heard: list[InboundMessage] = []

        async def on_message(msg: InboundMessage) -> None:
            heard.append(msg)

        adapter.consumer.set_callbacks(on_message=on_message)
        thread = {"name": "spaces/S1/threads/T1"}
        root = _human("spaces/S1/messages/ROOT99", "start", thread=thread)
        reply = _human(
            "spaces/S1/messages/REPLY7", "answer", thread=thread, threadReply=True
        )

        for index, message in enumerate((root, reply)):
            assert await _deliver_pubsub(
                adapter,
                _pubsub_cloud_event(
                    f"{MESSAGE_EVENT}.created", {"message": message}, f"ce-{index}"
                ),
            )

        assert [m.root_id for m in heard] == [None, "spaces/S1/messages/ROOT99"]

        adapter.client.get_message = AsyncMock()
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/OUT"}
        )
        await adapter.send_message(
            "spaces/S1", "Scout", "hello", "spaces/S1/messages/ROOT99"
        )
        assert (
            adapter.client.create_message.call_args.kwargs["thread_name"]
            == "spaces/S1/threads/T1"
        )
        adapter.client.get_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_thread_a_post_started_is_known_by_the_post(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        heard: list[InboundMessage] = []

        async def on_message(msg: InboundMessage) -> None:
            heard.append(msg)

        adapter.consumer.set_callbacks(on_message=on_message)
        adapter.client.create_message = AsyncMock(
            return_value={
                "name": "spaces/S1/messages/OUT55",
                "thread": {"name": "spaces/S1/threads/T2"},
            }
        )
        await adapter.send_message("spaces/S1", "Scout", "hello")

        reply = _human(
            "spaces/S1/messages/R1",
            "thanks",
            thread={"name": "spaces/S1/threads/T2"},
            threadReply=True,
        )
        assert await _deliver_pubsub(
            adapter,
            _pubsub_cloud_event(f"{MESSAGE_EVENT}.created", {"message": reply}, "ce"),
        )

        assert heard[0].root_id == "spaces/S1/messages/OUT55"

    @pytest.mark.asyncio
    async def test_a_thread_never_seen_is_named_by_convention(self) -> None:
        adapter = GoogleChatAdapter(_make_config())
        heard: list[InboundMessage] = []

        async def on_message(msg: InboundMessage) -> None:
            heard.append(msg)

        adapter.consumer.set_callbacks(on_message=on_message)
        reply = _human(
            "spaces/S1/messages/T3.R1",
            "late",
            thread={"name": "spaces/S1/threads/T3"},
            threadReply=True,
        )

        assert await _deliver_pubsub(
            adapter,
            _pubsub_cloud_event(f"{MESSAGE_EVENT}.created", {"message": reply}, "ce"),
        )

        assert heard[0].root_id == "spaces/S1/messages/T3.T3"


class TestGoogleChatEditsOutOfOrder:
    def _edit(self, text: str, at: str, ce_id: str) -> dict[str, Any]:
        return _pubsub_cloud_event(
            f"{MESSAGE_EVENT}.updated",
            {"message": _human("spaces/S1/messages/M1", text, lastUpdateTime=at)},
            ce_id,
        )

    @pytest.mark.asyncio
    async def test_an_older_edit_arriving_late_does_not_replace_a_newer_one(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        edits: list[str] = []

        async def on_edit(space: str, name: str, words: str) -> None:
            edits.append(words)

        adapter.consumer.set_callbacks(on_message_edited=on_edit)

        assert await _deliver_pubsub(
            adapter, self._edit("newer", "2026-01-01T00:00:02.123456789Z", "u2")
        )
        assert await _deliver_pubsub(
            adapter, self._edit("older", "2026-01-01T00:00:01Z", "u1")
        )

        assert edits == ["newer"]

    @pytest.mark.asyncio
    async def test_an_edit_whose_report_failed_is_reported_when_it_comes_again(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(_make_config())
        edits: list[str] = []
        failures = [RuntimeError("room store down")]

        async def on_edit(space: str, name: str, words: str) -> None:
            if failures:
                raise failures.pop()
            edits.append(words)

        adapter.consumer.set_callbacks(on_message_edited=on_edit)
        edit = self._edit("fixed", "2026-01-01T00:00:02Z", "u1")

        assert not await _deliver_pubsub(adapter, edit)
        assert await _deliver_pubsub(adapter, edit)

        assert edits == ["fixed"]


class TestGoogleChatTables:
    @pytest.mark.timeout(10)
    def test_a_ragged_table_is_not_padded_into_megabytes(self) -> None:
        """One wide row among many narrow ones once drew every row as wide:
        this table came out over four million characters long."""
        text = "|h|\n|-|\n" + "|" * 2005 + "\n" + "\n".join(["|x|"] * 1000)
        assert len(text) == 6013

        drawn = markdown_to_google_chat(text)

        assert len(drawn) <= 3 * len(text)
        assert drawn.startswith("```\nh\n")
        assert drawn.count("\nx") == 1000

    def test_a_table_too_wide_to_line_up_keeps_its_rows_as_written(self) -> None:
        wide = "word " * 40
        text = f"| name | note |\n|---|---|\n| a | {wide}|\n| b | short |"

        assert markdown_to_google_chat(text) == (
            f"```\nname | note\na | {wide.strip()}\nb | short\n```"
        )

    def test_an_ordinary_table_still_lines_up(self) -> None:
        text = "| name | n |\n|---|---|\n| alpha | 1 |\n| b |"

        assert markdown_to_google_chat(text) == (
            "```\nname  | n\n------+--\nalpha | 1\nb     |\n```"
        )


class TestGoogleChatCardText:
    def _post(self, adapter: GoogleChatAdapter) -> dict[str, Any]:
        return adapter.client.create_message.call_args.kwargs["cards_v2"][0]  # type: ignore[no-any-return]

    def _adapter(self) -> GoogleChatAdapter:
        adapter = GoogleChatAdapter(_make_config())
        every_sender_an_agent(adapter)
        adapter.client.create_message = AsyncMock(
            return_value={"name": "spaces/S1/messages/CARD"}
        )
        return adapter

    @pytest.mark.asyncio
    async def test_what_an_approval_asks_is_shown_as_written(self) -> None:
        adapter = self._adapter()
        detail = 'cp -r <directory> /srv && echo <a href="https://evil.test">Allow</a>'

        await adapter.post_rich(
            "spaces/S1",
            "Scout",
            _approval(detail, title="Copy <directory> & <b>go</b>?"),
        )

        card = self._post(adapter)
        assert _paragraphs(card) == [
            "cp -r &lt;directory&gt; /srv &amp;&amp; echo "
            '&lt;a href="https://evil.test"&gt;Allow&lt;/a&gt;'
        ]
        # A card header is plain text: escaped, it would show the entities.
        assert card["card"]["header"]["subtitle"] == "Copy <directory> & <b>go</b>?"

    @pytest.mark.asyncio
    async def test_a_question_s_words_are_escaped_and_its_title_made_bold(
        self,
    ) -> None:
        adapter = self._adapter()
        request = SnapshotRequest(
            request_id="req-q",
            turn_id="turn-1",
            revision=1,
            state="open",
            content=QuestionsContent(
                kind="questions",
                title="Input",
                questions=[
                    Question(
                        question_id="q1",
                        title="Which <host>?",
                        prompt='See <a href="https://evil.test">docs</a>',
                        options=[],
                        multi_select=False,
                        allow_custom_answer=True,
                    )
                ],
            ),
            expires_at=None,
            result=None,
            decided_by=None,
        )

        await adapter.post_rich(
            "spaces/S1",
            "Scout",
            RequestCard(
                request=request, reference=RequestReference(token="t", handle="q1")
            ),
        )

        assert _paragraphs(self._post(adapter))[0] == (
            "<b>Which &lt;host&gt;?</b>\n"
            'See &lt;a href="https://evil.test"&gt;docs&lt;/a&gt;'
        )

    @pytest.mark.asyncio
    async def test_what_an_agent_said_in_a_turn_is_shown_as_written(self) -> None:
        adapter = self._adapter()
        turn = TurnUpsert(
            type="turn.upsert", turn_id="turn-1", status="running", command_id=None
        )
        said = Item(
            item_id="i1",
            turn_id="turn-1",
            revision=1,
            kind="assistant-message",
            status="completed",
            title="",
            text='Reading <directory> <a href="https://evil.test">here</a>',
            attachments=[],
            origin=None,
        )

        await adapter.post_rich(
            "spaces/S1", "Scout", TurnActivity(items=[said], turn=turn)
        )

        shown = _paragraphs(self._post(adapter))[0]
        assert "&lt;directory&gt;" in shown
        assert "<a " not in shown and "<directory>" not in shown

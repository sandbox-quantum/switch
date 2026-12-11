"""People's names, and what a Workspace Events subscription reports after a
message is posted: edits, deletions, people leaving, a space going away."""

from __future__ import annotations

import logging
import sys
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from switch_core.bridges.collaboration.google_chat.adapter import GoogleChatAdapter
from switch_core.bridges.collaboration.google_chat.client import (
    WORKSPACE_EVENT_TYPES,
    GoogleChatRefused,
)
from switch_core.bridges.collaboration.models import (
    BridgeOperationError,
    InboundAppJoin,
    InboundChannelRemoved,
    InboundCommand,
    InboundInteraction,
    InboundMessage,
    InboundMessageDeleted,
    InboundMessageEdited,
    InboundUserJoin,
    InboundUserLeave,
)

from .test_google_chat_adapter import (
    _answering,
    _deliver_pubsub,
    _google_error,
    _make_config,
    _operation,
    _pubsub_cloud_event,
    _subscription,
)

MESSAGE_EVENT = "google.workspace.chat.message.v1"
MEMBERSHIP_EVENT = "google.workspace.chat.membership.v1"


# Which CloudEvents envelope `_cloud_event` builds; `each_envelope` runs a
# test once under each.
_ENVELOPE = "binary"


@pytest.fixture(params=["binary", "structured"])
def each_envelope(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.modules[__name__], "_ENVELOPE", request.param)


def _cloud_event(ce_type: str, data: dict[str, Any], ce_id: str) -> dict[str, Any]:
    """The Pub/Sub message carrying a Workspace Events CloudEvent."""
    return _pubsub_cloud_event(ce_type, data, ce_id, envelope=_ENVELOPE)


def _message(name: str, text: str, **more: Any) -> dict[str, Any]:
    return {
        "name": name,
        "text": text,
        "space": {"name": "spaces/S1", "spaceType": "SPACE"},
        "sender": {"name": "users/123", "type": "HUMAN"},
        **more,
    }


class _Heard:
    """What an adapter reported to the bridge, in the order it did."""

    def __init__(self) -> None:
        self.messages: list[InboundMessage] = []
        self.commands: list[InboundCommand] = []
        self.user_joins: list[InboundUserJoin] = []
        self.app_joins: list[InboundAppJoin] = []
        self.interactions: list[InboundInteraction] = []
        self.edits: list[InboundMessageEdited] = []
        self.deletions: list[InboundMessageDeleted] = []
        self.removed: list[InboundChannelRemoved] = []
        self.leaves: list[InboundUserLeave] = []


async def _started(**config: Any) -> tuple[GoogleChatAdapter, _Heard]:
    """An adapter wired as the bridge wires it, pulling nothing."""
    adapter = GoogleChatAdapter(_make_config(**config))
    heard = _Heard()

    def keep(into: list[Any]) -> Any:
        async def handler(event: Any) -> None:
            into.append(event)

        return handler

    adapter.set_listening(False)
    adapter.set_interaction_handler(keep(heard.interactions))
    adapter.set_user_left_handler(keep(heard.leaves))
    adapter.set_takeback_handlers(
        on_message_deleted=keep(heard.deletions),
        on_message_edited=keep(heard.edits),
        on_channel_removed=keep(heard.removed),
    )
    await adapter.start(
        keep(heard.messages),
        keep(heard.commands),
        AsyncMock(),
        keep(heard.user_joins),
        keep(heard.app_joins),
    )
    adapter.client.get_member = AsyncMock(
        return_value={"member": {"name": "users/123", "displayName": "Alice"}}
    )
    return adapter, heard


async def _deliver(adapter: GoogleChatAdapter, event: dict[str, Any]) -> bool:
    """Deliver a Pub/Sub message as the pull loop does; whether it was acked."""
    return await _deliver_pubsub(adapter, event)


@pytest.mark.usefixtures("each_envelope")
class TestGoogleChatPeopleNames:
    @pytest.mark.asyncio
    async def test_a_sender_google_did_not_name_is_named_from_the_space_s_members(
        self,
    ) -> None:
        adapter, heard = await _started()

        for number in (1, 2):
            assert await _deliver(
                adapter,
                _cloud_event(
                    f"{MESSAGE_EVENT}.created",
                    {"message": _message(f"spaces/S1/messages/M{number}", "hello")},
                    f"ce-{number}",
                ),
            )

        assert [m.sender_name for m in heard.messages] == ["Alice", "Alice"]
        adapter.client.get_member.assert_awaited_once_with("spaces/S1", "users/123")

    @pytest.mark.asyncio
    async def test_a_name_google_gave_is_used_without_asking(self) -> None:
        adapter, heard = await _started()
        message = _message("spaces/S1/messages/M1", "hello")
        message["sender"]["displayName"] = "Alice Example"

        await _deliver(
            adapter, _cloud_event(f"{MESSAGE_EVENT}.created", {"message": message}, "c")
        )

        assert heard.messages[0].sender_name == "Alice Example"
        adapter.client.get_member.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_name_lookup_that_fails_does_not_cost_the_message(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        adapter, heard = await _started()
        adapter.client.get_member = AsyncMock(
            side_effect=GoogleChatRefused("no", status=403)
        )

        with caplog.at_level(logging.WARNING):
            for number in (1, 2):
                assert await _deliver(
                    adapter,
                    _cloud_event(
                        f"{MESSAGE_EVENT}.created",
                        {"message": _message(f"spaces/S1/messages/M{number}", "hi")},
                        f"ce-{number}",
                    ),
                )

        # Filed under the id, which `is_placeholder_username` knows to repair,
        # and the refusal is not asked for again with every message.
        assert [m.sender_name for m in heard.messages] == ["users/123", "users/123"]
        assert adapter.is_placeholder_username(heard.messages[0].sender_name)
        adapter.client.get_member.assert_awaited_once()
        assert any("users/123" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_a_press_and_a_command_name_the_person_too(self) -> None:
        adapter, heard = await _started()

        await adapter.consumer._handle_interaction_event(
            {
                "type": "CARD_CLICKED",
                "space": {"name": "spaces/S1", "type": "SPACE"},
                "user": {"name": "users/123", "type": "HUMAN"},
                "message": {"name": "spaces/S1/messages/CARD"},
                "action": {
                    "parameters": [
                        {"key": "token", "value": "tok"},
                        {"key": "action_id", "value": "switch:request-option:1"},
                    ]
                },
            },
            "evt-press",
        )
        await adapter.consumer._handle_interaction_event(
            {
                "type": "MESSAGE",
                "space": {"name": "spaces/S1", "type": "SPACE"},
                "message": _message("spaces/S1/messages/M9", "!help"),
            },
            "evt-command",
        )

        assert heard.interactions[0].sender_display_name == "Alice"
        assert heard.commands[0].sender_name == "Alice"

    def test_a_stored_id_or_stand_in_is_a_name_to_repair(self) -> None:
        adapter = GoogleChatAdapter(_make_config())

        assert adapter.is_placeholder_username("User")
        assert adapter.is_placeholder_username("users/1234567890")
        assert adapter.is_placeholder_username(" users/app ")
        assert not adapter.is_placeholder_username("Alice")
        assert not adapter.is_placeholder_username("Power User")
        assert not adapter.is_placeholder_username("users/123/extra")


@pytest.mark.usefixtures("each_envelope")
class TestGoogleChatEditsAndDeletes:
    @pytest.mark.asyncio
    async def test_a_space_subscription_asks_for_edits_deletes_and_leaves(
        self,
    ) -> None:
        client = _answering(
            [
                httpx.Response(
                    200, json=_operation(_subscription("subscriptions/1", "spaces/S1"))
                )
            ]
        )

        await client.create_workspace_events_subscription("spaces/S1", "topic")

        body = client._http_client.request.call_args.kwargs["json"]  # type: ignore[attr-defined]
        assert body["eventTypes"] == list(WORKSPACE_EVENT_TYPES)
        assert f"{MESSAGE_EVENT}.updated" in body["eventTypes"]
        assert f"{MESSAGE_EVENT}.deleted" in body["eventTypes"]
        assert f"{MEMBERSHIP_EVENT}.deleted" in body["eventTypes"]
        assert "google.workspace.chat.space.v1.deleted" in body["eventTypes"]

    @pytest.mark.asyncio
    async def test_an_edit_is_reported_only_when_the_words_changed(self) -> None:
        adapter, heard = await _started()
        name = "spaces/S1/messages/M1"
        await _deliver(
            adapter,
            _cloud_event(
                f"{MESSAGE_EVENT}.created", {"message": _message(name, "hello")}, "c1"
            ),
        )

        same_words = _cloud_event(
            f"{MESSAGE_EVENT}.updated",
            {"message": _message(name, "hello", lastUpdateTime="2026-01-01T00:00:01Z")},
            "u1",
        )
        new_words = _cloud_event(
            f"{MESSAGE_EVENT}.updated",
            {
                "message": _message(
                    name, "hello there", lastUpdateTime="2026-01-01T00:00:02Z"
                )
            },
            "u2",
        )
        assert await _deliver(adapter, same_words)
        assert heard.edits == []

        assert await _deliver(adapter, new_words)
        # A redelivery of the same event is dropped.
        assert await _deliver(adapter, new_words)

        assert heard.edits == [
            InboundMessageEdited(
                channel_id="spaces/S1", message_ref=name, content="hello there"
            )
        ]

    @pytest.mark.asyncio
    async def test_an_update_to_a_message_nobody_edited_is_not_an_edit(self) -> None:
        adapter, heard = await _started()

        # A link preview arriving updates the message and leaves no edit time.
        assert await _deliver(
            adapter,
            _cloud_event(
                f"{MESSAGE_EVENT}.updated",
                {"message": _message("spaces/S1/messages/M1", "see https://x.test")},
                "u1",
            ),
        )

        assert heard.edits == []

    @pytest.mark.asyncio
    async def test_an_edit_that_names_only_the_message_is_read_from_google(
        self,
    ) -> None:
        adapter, heard = await _started()
        name = "spaces/S1/messages/M1"
        adapter.client.get_message = AsyncMock(
            return_value=_message(name, "fixed", lastUpdateTime="2026-01-01T00:00:02Z")
        )

        assert await _deliver(
            adapter,
            _cloud_event(f"{MESSAGE_EVENT}.updated", {"message": {"name": name}}, "u1"),
        )

        assert [e.content for e in heard.edits] == ["fixed"]

    @pytest.mark.asyncio
    async def test_an_edit_google_would_not_show_is_left_for_redelivery(self) -> None:
        adapter, heard = await _started()
        adapter.client.get_message = AsyncMock(
            side_effect=BridgeOperationError("503 backend unavailable")
        )

        assert not await _deliver(
            adapter,
            _cloud_event(
                f"{MESSAGE_EVENT}.updated",
                {"message": {"name": "spaces/S1/messages/M1"}},
                "u1",
            ),
        )
        assert heard.edits == []

    @pytest.mark.asyncio
    async def test_the_app_s_own_edit_is_not_reported(self) -> None:
        adapter, heard = await _started()
        message = _message(
            "spaces/S1/messages/M1", "redrawn", lastUpdateTime="2026-01-01T00:00:02Z"
        )
        message["sender"] = {"name": "users/999", "type": "BOT"}

        await _deliver(
            adapter, _cloud_event(f"{MESSAGE_EVENT}.updated", {"message": message}, "u")
        )

        assert heard.edits == []

    @pytest.mark.asyncio
    async def test_a_deleted_message_is_reported_once(self) -> None:
        adapter, heard = await _started()
        event = _cloud_event(
            f"{MESSAGE_EVENT}.deleted",
            {"message": {"name": "spaces/S1/messages/M1"}},
            "d1",
        )

        assert await _deliver(adapter, event)
        assert await _deliver(adapter, event)

        assert heard.deletions == [
            InboundMessageDeleted(
                channel_id="spaces/S1", message_ref="spaces/S1/messages/M1"
            )
        ]

    @pytest.mark.asyncio
    async def test_a_batch_reports_each_message_in_it(self) -> None:
        adapter, heard = await _started()

        assert await _deliver(
            adapter,
            _cloud_event(
                f"{MESSAGE_EVENT}.batchCreated",
                {
                    "messages": [
                        {"message": _message("spaces/S1/messages/M1", "one")},
                        {"message": _message("spaces/S1/messages/M2", "two")},
                    ]
                },
                "b1",
            ),
        )
        assert await _deliver(
            adapter,
            _cloud_event(
                f"{MESSAGE_EVENT}.batchUpdated",
                {
                    "messages": [
                        {
                            "message": _message(
                                "spaces/S1/messages/M1",
                                "one!",
                                lastUpdateTime="2026-01-01T00:00:02Z",
                            )
                        },
                        {
                            "message": _message(
                                "spaces/S1/messages/M2",
                                "two",
                                lastUpdateTime="2026-01-01T00:00:02Z",
                            )
                        },
                    ]
                },
                "b2",
            ),
        )
        batch_deleted = _cloud_event(
            f"{MESSAGE_EVENT}.batchDeleted",
            {
                "messages": [
                    {"message": {"name": "spaces/S1/messages/M1"}},
                    {"message": {"name": "spaces/S1/messages/M2"}},
                ]
            },
            "b3",
        )
        assert await _deliver(adapter, batch_deleted)
        assert await _deliver(adapter, batch_deleted)

        assert [m.content for m in heard.messages] == ["one", "two"]
        assert [(e.message_ref, e.content) for e in heard.edits] == [
            ("spaces/S1/messages/M1", "one!")
        ]
        assert [d.message_ref for d in heard.deletions] == [
            "spaces/S1/messages/M1",
            "spaces/S1/messages/M2",
        ]


@pytest.mark.usefixtures("each_envelope")
class TestGoogleChatPeopleComingAndGoing:
    @pytest.mark.asyncio
    async def test_someone_leaving_a_space_is_reported(self) -> None:
        adapter, heard = await _started()
        await _deliver(
            adapter,
            _cloud_event(
                f"{MESSAGE_EVENT}.created",
                {"message": _message("spaces/S1/messages/M1", "bye")},
                "c1",
            ),
        )
        event = _cloud_event(
            f"{MEMBERSHIP_EVENT}.deleted",
            {
                "membership": {
                    "name": "spaces/S1/members/123",
                    "member": {"name": "users/123", "type": "HUMAN"},
                }
            },
            "m1",
        )

        assert await _deliver(adapter, event)
        assert await _deliver(adapter, event)

        assert heard.leaves == [
            InboundUserLeave(
                channel_id="spaces/S1",
                external_user_id="users/123",
                external_username="Alice",
            )
        ]

    @pytest.mark.asyncio
    async def test_a_leave_that_names_only_the_membership_still_says_who(self) -> None:
        adapter, heard = await _started()

        assert await _deliver(
            adapter,
            _cloud_event(
                f"{MEMBERSHIP_EVENT}.batchDeleted",
                {
                    "memberships": [
                        {"membership": {"name": "spaces/S1/members/123"}},
                        {"membership": {"name": "spaces/S1/members/456"}},
                    ]
                },
                "m1",
            ),
        )

        assert [
            (leave.channel_id, leave.external_user_id) for leave in heard.leaves
        ] == [
            ("spaces/S1", "users/123"),
            ("spaces/S1", "users/456"),
        ]
        # A space no longer names someone who left it, so it is not asked,
        # and nobody's name is made up.
        assert [leave.external_username for leave in heard.leaves] == [None, None]
        adapter.client.get_member.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_app_leaving_or_joining_is_not_a_person(self) -> None:
        adapter, heard = await _started()
        membership = {
            "name": "spaces/S1/members/999",
            "member": {"name": "users/999", "type": "BOT"},
        }

        for kind in ("created", "deleted"):
            assert await _deliver(
                adapter,
                _cloud_event(
                    f"{MEMBERSHIP_EVENT}.{kind}", {"membership": membership}, kind
                ),
            )

        assert heard.leaves == []
        assert heard.user_joins == []

    @pytest.mark.asyncio
    async def test_a_join_carries_the_space_s_own_type_and_the_person_s_name(
        self,
    ) -> None:
        adapter, heard = await _started()
        adapter.client.get_space = AsyncMock(
            return_value={
                "name": "spaces/DM1",
                "spaceType": "DIRECT_MESSAGE",
                "displayName": "",
            }
        )

        for member, ce_id in (("123", "j1"), ("456", "j2")):
            assert await _deliver(
                adapter,
                _cloud_event(
                    f"{MEMBERSHIP_EVENT}.created",
                    {
                        "membership": {
                            "name": f"spaces/DM1/members/{member}",
                            "member": {"name": f"users/{member}", "type": "HUMAN"},
                        }
                    },
                    ce_id,
                ),
            )

        assert [j.channel_type for j in heard.user_joins] == ["direct", "direct"]
        assert heard.user_joins[0].channel_id == "spaces/DM1"
        assert heard.user_joins[0].external_username == "Alice"
        adapter.client.get_space.assert_awaited_once_with("spaces/DM1")

    @pytest.mark.asyncio
    async def test_a_deleted_space_is_reported_and_no_longer_renewed(self) -> None:
        adapter, heard = await _started(
            user_client_id="id", user_client_secret="s", user_refresh_token="r"
        )
        adapter.client.create_workspace_events_subscription = AsyncMock(
            return_value={"name": "subscriptions/1"}
        )
        await adapter.workspace_events_mgr.ensure_space_subscription("spaces/S1")
        event = _cloud_event(
            "google.workspace.chat.space.v1.deleted",
            {"space": {"name": "spaces/S1"}},
            "s1",
        )

        assert await _deliver(adapter, event)
        assert await _deliver(adapter, event)

        assert heard.removed == [
            InboundChannelRemoved(channel_id="spaces/S1", deleted=True)
        ]
        assert adapter.workspace_events_mgr.active_subscriptions == {}

    @pytest.mark.asyncio
    async def test_being_added_to_a_space_twice_over_is_one_join(self) -> None:
        adapter, heard = await _started()
        adapter.workspace_events_mgr.ensure_space_subscription = AsyncMock()
        payload = {
            "type": "ADDED_TO_SPACE",
            "space": {"name": "spaces/S1", "type": "SPACE", "displayName": "Eng"},
        }

        assert await adapter.consumer._handle_interaction_event(payload, "evt-1")
        assert await adapter.consumer._handle_interaction_event(payload, "evt-1")

        assert len(heard.app_joins) == 1


class TestGoogleChatListings:
    @pytest.mark.asyncio
    async def test_every_page_of_spaces_is_read(self) -> None:
        client = _answering(
            [
                httpx.Response(
                    200, json={"spaces": [{"name": "spaces/A"}], "nextPageToken": "p2"}
                ),
                httpx.Response(200, json={"spaces": [{"name": "spaces/B"}]}),
            ]
        )

        spaces = await client.list_spaces()

        assert [s["name"] for s in spaces] == ["spaces/A", "spaces/B"]
        calls = client._http_client.request.call_args_list  # type: ignore[attr-defined]
        assert calls[1].kwargs["params"] == {"pageToken": "p2"}

    @pytest.mark.asyncio
    async def test_every_page_of_subscriptions_is_read(self) -> None:
        client = _answering(
            [
                httpx.Response(
                    200,
                    json={
                        "subscriptions": [{"name": "subscriptions/1"}],
                        "nextPageToken": "p2",
                    },
                ),
                httpx.Response(
                    200, json={"subscriptions": [{"name": "subscriptions/2"}]}
                ),
            ]
        )
        client.auth_manager.get_user_token = AsyncMock(return_value="user-token")  # type: ignore[method-assign]

        subscriptions = await client.list_workspace_events_subscriptions()

        assert [s["name"] for s in subscriptions] == [
            "subscriptions/1",
            "subscriptions/2",
        ]
        calls = client._http_client.request.call_args_list  # type: ignore[attr-defined]
        assert calls[1].kwargs["params"]["pageToken"] == "p2"
        assert "event_types" in calls[1].kwargs["params"]["filter"]

    @pytest.mark.asyncio
    async def test_a_subscription_listing_google_refuses_is_warned_about(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        adapter = GoogleChatAdapter(
            _make_config(
                user_client_id="id", user_client_secret="s", user_refresh_token="r"
            )
        )
        adapter.client = _answering([_google_error(403, "PERMISSION_DENIED")])
        adapter.client.auth_manager.get_user_token = AsyncMock(return_value="t")  # type: ignore[method-assign]
        adapter.workspace_events_mgr._client = adapter.client
        adapter.client.list_spaces = AsyncMock(return_value=[])  # type: ignore[method-assign]

        with caplog.at_level(logging.WARNING):
            await adapter.workspace_events_mgr.reconcile_subscriptions()

        assert any(
            r.levelname == "WARNING" and "PERMISSION_DENIED" in r.getMessage()
            for r in caplog.records
        )

    @pytest.mark.asyncio
    async def test_a_subscription_made_for_fewer_events_is_asked_for_the_rest(
        self,
    ) -> None:
        adapter = GoogleChatAdapter(
            _make_config(
                user_client_id="id", user_client_secret="s", user_refresh_token="r"
            )
        )
        adapter.client.list_workspace_events_subscriptions = AsyncMock(
            return_value=[
                _subscription(
                    "subscriptions/old",
                    "spaces/S1",
                    eventTypes=[
                        f"{MESSAGE_EVENT}.created",
                        f"{MEMBERSHIP_EVENT}.created",
                    ],
                ),
                _subscription("subscriptions/current", "spaces/S2"),
            ]
        )
        adapter.client.list_spaces = AsyncMock(return_value=[])
        adapter.client.patch_workspace_events_subscription_event_types = AsyncMock(
            return_value={}
        )

        await adapter.workspace_events_mgr.reconcile_subscriptions()

        adapter.client.patch_workspace_events_subscription_event_types.assert_awaited_once_with(
            "subscriptions/old"
        )
        assert set(adapter.workspace_events_mgr.active_subscriptions) == {
            "spaces/S1",
            "spaces/S2",
        }

"""What Google Chat does the way the other platforms do: who answered a
card, what kind of space a room is bound to, answers given on the card, a
working card that keeps pace and goes away, people found in connected spaces,
files offered as a link, both event formats, and spaces made from Switch."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from switch_core.bridges.collaboration.adapter import (
    RequestCard,
    RequestReference,
)
from switch_core.bridges.collaboration.google_chat.adapter import GoogleChatAdapter
from switch_core.bridges.collaboration.google_chat.client import GoogleChatRefused
from switch_core.bridges.collaboration.google_chat.consumer import (
    channel_type_of_space,
)
from switch_core.bridges.collaboration.models import (
    ChannelType,
    InboundAppJoin,
    InboundMessage,
)
from switch_core.sessions.contract import (
    ApprovalContent,
    ApprovalOption,
    ApprovalResult,
    RequestSettled,
    SnapshotRequest,
)

from .agent_senders import every_sender_an_agent
from .test_google_chat_adapter import _make_config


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

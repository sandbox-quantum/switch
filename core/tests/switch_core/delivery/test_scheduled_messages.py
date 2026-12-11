"""A room schedule's post tells the agents it wakes that a schedule sent it,
so a session host does not report a quiet turn as an unanswered question."""

from __future__ import annotations

from typing import Any

from switch_core.bridges.agent.protocol.message_events import message_event
from switch_core.clients.admin_messages import PLATFORM_MARKER
from switch_core.transport.types import InboundMessage


def _event(marker: dict[str, Any] | None) -> InboundMessage:
    content: dict[str, Any] = {"body": "@triage Sweep the channel."}
    if marker is not None:
        content[PLATFORM_MARKER] = marker
    return InboundMessage(
        room_id="room-1",
        event_id="$m1",
        sender="@switch-admin:test",
        timestamp=1,
        content=content,
        body="@triage Sweep the channel.",
        sender_name="Switch",
    )


def _scheduled(marker: dict[str, Any] | None) -> bool:
    return message_event(
        room_id="room-1",
        bridge_id=None,
        channel_type="channel_public",
        event=_event(marker),
        addressed=True,
        sender_name="Switch",
        body="@triage Sweep the channel.",
        thread_id=None,
    ).payload.scheduled  # type: ignore[union-attr]


def test_a_schedules_post_is_marked_scheduled() -> None:
    marker = {
        "on_behalf_of": {"user_id": "user-1", "name": "minder", "agent_id": "a-1"},
        "schedule_id": "schedule-1",
    }
    assert _scheduled(marker) is True


def test_other_platform_posts_and_peoples_messages_are_not() -> None:
    kickoff = {"on_behalf_of": {"user_id": "user-1", "name": "Priya"}}
    assert _scheduled(kickoff) is False
    assert _scheduled(None) is False

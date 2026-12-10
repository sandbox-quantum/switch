"""A typed answer an approval card took is marked, so following the
conversation does not deliver it to an agent as well."""

from __future__ import annotations

from datetime import UTC, datetime

from switch_core.bridges.collaboration.collaboration_core import (
    _inbound_extra_content,
)
from switch_core.bridges.collaboration.models import InboundMessage
from switch_core.clients.admin_messages import CARD_ANSWER_MARKER
from switch_core.decision.routing import RoutingMode
from switch_core.delivery.conversation import (
    ConversationMessage,
    ConversationSettings,
    may_follow,
)


def _msg() -> InboundMessage:
    return InboundMessage(
        channel_id="chan-1",
        channel_type="channel_public",
        sender_id="ext-id",
        sender_name="alice",
        content="yes",
        message_ref="post-1",
        root_id="card-post",
    )


def _follows(content: dict[str, object] | None) -> bool:
    return may_follow(
        ConversationSettings(
            window_seconds=300, default_routing=RoutingMode.FOLLOW_UPS
        ),
        channel_type="channel_public",
        message=ConversationMessage(
            event_id="$answer",
            sender="@alice:test",
            body="yes",
            content=content or {},
            thread_root_id="$card",
            sent_at=datetime(2026, 1, 1, tzinfo=UTC),
        ),
    )


def test_an_answer_the_card_took_is_marked_and_not_followed() -> None:
    content = _inbound_extra_content(_msg(), None, answered_card=True)

    assert content == {CARD_ANSWER_MARKER: True}
    assert not _follows(content)


def test_any_other_message_is_not_marked() -> None:
    content = _inbound_extra_content(_msg(), None, answered_card=False)

    assert content is None
    assert _follows(content)

"""A platform post already in its room is not handed in a second time.

The bridge records each post it hands in (`bridge_message_map`, post id to
room event). A second copy of the same post, which a bridge can see when it
hears each post on several connections or fetches posts it missed, finds that
record and stops before it becomes a second message.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import InboundMessage


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class _MapStore:
    """The bridge's post records, by (bridge, post id)."""

    def __init__(self, rows: dict[tuple[str, str], str]) -> None:
        self._rows = rows
        self.lookups: list[str] = []

    async def get_by_external_post_id(
        self, session: Any, bridge_id: str, external_post_id: str
    ) -> SimpleNamespace | None:
        self.lookups.append(external_post_id)
        channel = self._rows.get((bridge_id, external_post_id))
        if channel is None:
            return None
        return SimpleNamespace(
            external_channel_id=channel, transport_event_id="$already-there"
        )


def _message(*, ref: str = "post-1", channel: str = "chan-1") -> InboundMessage:
    return InboundMessage(
        channel_id=channel,
        channel_type="channel_public",
        sender_id="ext-alice",
        sender_name="alice",
        content="hello",
        message_ref=ref,
    )


def _checker(rows: dict[tuple[str, str], str]) -> SimpleNamespace:
    bridge = SimpleNamespace(
        _bridge_id="bridge-1",
        _session_factory=_Session,
        _bridge_message_map_store=_MapStore(rows),
    )
    bridge._already_handed_in = lambda msg: CollaborationCore._already_handed_in(
        bridge, msg
    )
    return bridge


class TestAlreadyHandedIn:
    async def test_the_same_id_in_another_channel_is_another_post(self) -> None:
        """Some platforms number messages per chat."""
        bridge = _checker({("bridge-1", "42"): "chat-a"})

        assert (
            await bridge._already_handed_in(_message(ref="42", channel="chat-b"))
            is False
        )

    async def test_another_bridges_record_does_not_count(self) -> None:
        bridge = _checker({("bridge-2", "post-1"): "chan-1"})

        assert await bridge._already_handed_in(_message()) is False

    async def test_a_post_with_no_id_is_never_taken_as_a_copy(self) -> None:
        bridge = _checker({("bridge-1", ""): "chan-1"})

        assert await bridge._already_handed_in(_message(ref="")) is False
        assert bridge._bridge_message_map_store.lookups == []

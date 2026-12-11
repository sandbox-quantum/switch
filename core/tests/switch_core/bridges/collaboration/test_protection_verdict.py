"""A protection verdict edits or deletes the bridged copy of a message, except
on a platform that can do neither, where the message stays as posted."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.collaboration.collaboration_core import CollaborationCore


class _NullSession:
    async def __aenter__(self) -> _NullSession:
        return self

    async def __aexit__(self, *_a: object) -> bool:
        return False

    async def commit(self) -> None:
        return None


class _Platform:
    platform_name = "Test"

    def __init__(self, *, edits_messages: bool) -> None:
        self.edits_messages = edits_messages
        self.calls: list[tuple[str, ...]] = []

    def translate_outbound(self, content: str) -> str:
        return content

    async def update_message(
        self, channel_id: str, message_ref: str, new_content: str
    ) -> None:
        self.calls.append(("update_message", channel_id, message_ref, new_content))

    async def delete_message(self, channel_id: str, message_ref: str) -> None:
        self.calls.append(("delete_message", channel_id, message_ref))


def _bridge(platform: _Platform) -> Any:
    deleted: list[str] = []

    async def get_by_transport_event_id(
        _session: object, _bridge_id: str, _event_id: str
    ) -> SimpleNamespace:
        return SimpleNamespace(external_channel_id="C1", external_post_id="P1")

    async def delete_by_transport_event_id(
        _session: object, _bridge_id: str, event_id: str
    ) -> None:
        deleted.append(event_id)

    return SimpleNamespace(
        _bridge_id="bridge-1",
        _adapter=platform,
        _session_factory=_NullSession,
        _bridge_message_map_store=SimpleNamespace(
            get_by_transport_event_id=get_by_transport_event_id,
            delete_by_transport_event_id=delete_by_transport_event_id,
        ),
        deleted=deleted,
    )


@pytest.mark.parametrize(
    ("new_content", "call"),
    [(None, "delete_message"), ("[redacted]", "update_message")],
)
async def test_a_verdict_changes_the_bridged_message(
    new_content: str | None, call: str
) -> None:
    platform = _Platform(edits_messages=True)

    await CollaborationCore.handle_protection_verdict(
        _bridge(platform), "$event", new_content
    )

    assert [made[0] for made in platform.calls] == [call]


@pytest.mark.parametrize("new_content", [None, "[redacted]"])
async def test_a_verdict_leaves_the_message_where_it_cannot_be_changed(
    new_content: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    platform = _Platform(edits_messages=False)
    bridge = _bridge(platform)

    with caplog.at_level(logging.ERROR):
        await CollaborationCore.handle_protection_verdict(bridge, "$event", new_content)

    assert platform.calls == []
    assert bridge.deleted == []
    [record] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert "stays as posted" in record.getMessage()

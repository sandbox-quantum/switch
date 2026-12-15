"""A file the platform went on throttling is handed back, as a message is.

`Consumer._handle_media` logs and moves on from whatever a handler raises,
which is right for a file that cannot be posted and wrong for one the
platform only asked to have later: that one must reach the transport as
`DeliveryDeferred`, so the room's progress stays before it.
"""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.collaboration.adapter import PlatformThrottled
from switch_core.clients.workspace_consumer import WorkspaceConsumer
from switch_core.transport import InboundMedia, RoomRef
from switch_core.transport.types import DeliveryDeferred


def _consumer(raises: Exception) -> WorkspaceConsumer:
    async def handle_outbound_media(*_args: Any) -> None:
        raise raises

    consumer = object.__new__(WorkspaceConsumer)
    consumer.actor = SimpleNamespace(transport_user_id="@bridge:s")  # type: ignore[assignment]
    consumer._collaboration_core = SimpleNamespace(  # type: ignore[assignment]
        bridge_type="slack",
        handle_outbound_media=handle_outbound_media,
        log_scope=contextlib.nullcontext,
    )
    consumer._held = {}
    consumer._workers = {}
    return consumer


def _file() -> InboundMedia:
    return InboundMedia(
        room_id="!room:s",
        event_id="$file",
        sender="@agent:s",
        timestamp=1700000000000,
        content={},
        body="plan.pdf",
        sender_name="scout",
        msgtype="m.file",
        uri="mxc://s/abc",
        filename="plan.pdf",
        mimetype="application/pdf",
        size=5,
    )


async def test_a_throttled_file_is_deferred_for_the_wait_the_platform_named() -> None:
    consumer = _consumer(PlatformThrottled("ratelimited", retry_after=7.0))

    with pytest.raises(DeliveryDeferred) as deferred:
        await consumer._handle_media(RoomRef("!room:s"), _file())

    assert deferred.value.retry_after == 7.0


async def test_a_file_that_fails_otherwise_is_still_logged_and_passed() -> None:
    consumer = _consumer(RuntimeError("the channel is gone"))

    await consumer._handle_media(RoomRef("!room:s"), _file())

"""A client leaving a live chat feed mid-read lets the read finish.

The web dashboard opens the chat and activity feeds on every page load and
closes them on the next, so a feed is often cancelled while it is reading the
database. Cancelling the read there would close its pooled connection
mid-query, which the pool logs as an error. A feed that leaves while its first
pass is still queued for a slot leaves without reading.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.chats.stream_reads import StreamReads
from switch_core.gateway import chats as chats_routes


class _Service:
    """The parts of the chat service the feeds touch before their first frame."""

    def __init__(self, first_slots: int | None = None) -> None:
        self.stream_reads = StreamReads(None, first_slots)

    def watch_memberships(self, *_args: Any) -> None:
        pass

    def unwatch_memberships(self, *_args: Any) -> None:
        pass

    async def sync_owned_rooms(self, *_args: Any) -> None:
        pass


async def test_a_feed_cancelled_mid_read_lets_the_read_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def slow_read(*_args: Any) -> set[str] | None:
        started.set()
        await release.wait()
        finished.set()
        return None

    monkeypatch.setattr(chats_routes, "_readable_room_ids", slow_read)

    async def still_current() -> bool:
        return True

    stream = chats_routes.chat_activity_events(
        _Service(),  # type: ignore[arg-type]
        "tenant",
        SimpleNamespace(id="user"),  # type: ignore[arg-type]
        room_kind=None,
        ping_seconds=60,
        recheck_seconds=60,
        reread_seconds=60,
        queue_max=10,
        session_current=still_current,
    )
    consumer = asyncio.create_task(anext(stream, None))
    await started.wait()
    consumer.cancel()
    await asyncio.sleep(0)
    assert not finished.is_set()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    assert finished.is_set()


async def still_current() -> bool:
    return True


async def test_a_chat_feed_that_leaves_while_queued_never_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    passes: list[bool] = []

    async def refresh(
        _stream: Any, _read: Any, initial: bool
    ) -> tuple[list[bytes], bool]:
        passes.append(initial)
        return [], True

    monkeypatch.setattr(chats_routes._ChatStream, "refresh", refresh)
    service = _Service(first_slots=1)
    stream = chats_routes.chat_events(
        service,  # type: ignore[arg-type]
        "tenant",
        SimpleNamespace(id="user"),  # type: ignore[arg-type]
        {},
        room_kind=None,
        ping_seconds=60,
        recheck_seconds=60,
        reread_seconds=60,
        session_current=still_current,
    )
    async with service.stream_reads.first_slot():
        consumer = asyncio.create_task(anext(stream, None))
        await asyncio.sleep(0.05)
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
    await asyncio.sleep(0.05)
    assert passes == []

    # One that stays reads as soon as the slot is free.
    staying = chats_routes.chat_events(
        service,  # type: ignore[arg-type]
        "tenant",
        SimpleNamespace(id="user"),  # type: ignore[arg-type]
        {},
        room_kind=None,
        ping_seconds=60,
        recheck_seconds=60,
        reread_seconds=60,
        session_current=still_current,
    )
    assert await asyncio.wait_for(anext(staying), 5) == chats_routes._frame("ready", {})
    await staying.aclose()
    assert passes == [True]


async def test_an_activity_feed_that_leaves_while_queued_never_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []

    async def read(*_args: Any) -> set[str] | None:
        reads.append("read")
        return None

    monkeypatch.setattr(chats_routes, "_readable_room_ids", read)
    service = _Service(first_slots=1)
    stream = chats_routes.chat_activity_events(
        service,  # type: ignore[arg-type]
        "tenant",
        SimpleNamespace(id="user"),  # type: ignore[arg-type]
        room_kind=None,
        ping_seconds=60,
        recheck_seconds=60,
        reread_seconds=60,
        queue_max=10,
        session_current=still_current,
    )
    async with service.stream_reads.first_slot():
        consumer = asyncio.create_task(anext(stream, None))
        await asyncio.sleep(0.05)
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
    await asyncio.sleep(0.05)
    assert reads == []

    # One that stays reads as soon as the slot is free.
    staying = chats_routes.chat_activity_events(
        service,  # type: ignore[arg-type]
        "tenant",
        SimpleNamespace(id="user"),  # type: ignore[arg-type]
        room_kind=None,
        ping_seconds=60,
        recheck_seconds=60,
        reread_seconds=60,
        queue_max=10,
        session_current=still_current,
    )
    assert await asyncio.wait_for(anext(staying, None), 5) is None
    assert reads == ["read"]

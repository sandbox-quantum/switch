"""What a post's files are held to before they are stored
(`delivery/media_limits.py`), against real Postgres for the workspace's
stored total: what every process sees is what the database holds."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import MediaBlob, Message, MessageAttachment, Room
from switch_core.db.stores.message_store import MessageStore
from switch_core.delivery.media_limits import (
    RECOUNT_AFTER,
    RECOUNT_NEAR_QUOTA,
    MediaLimits,
    MediaPostTooLarge,
    MediaRateLimited,
    WorkspaceMediaFull,
)
from switch_core.observability.catalogue import (
    MEDIA_STORED_BYTES_LARGEST,
    MEDIA_WORKSPACES_NEAR_QUOTA,
)
from switch_core.retention.service import RetentionService


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _limits(
    clock: _Clock | None = None,
    *,
    files: int = 3,
    post: int = 100,
    burst: int = 1000,
    per_second: float = 10.0,
    quota: int = 10_000,
) -> MediaLimits:
    return MediaLimits(
        files_per_post=files,
        bytes_per_post=post,
        sender_bytes_burst=burst,
        sender_bytes_per_second=per_second,
        workspace_quota_bytes=quota,
        clock=clock or _Clock(),
    )


async def _admit(
    limits: MediaLimits,
    session_factory: async_sessionmaker[AsyncSession],
    sizes: list[int],
    sender: str = "sender-a",
) -> None:
    async with session_factory() as session:
        await limits.admit(session, sender, sizes, actor="agent")


async def test_a_post_of_too_many_files_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    with pytest.raises(MediaPostTooLarge, match="has 4 files.*at most 3"):
        await _admit(_limits(), session_factory, [1, 1, 1, 1])
    await _admit(_limits(), session_factory, [1, 1, 1])


async def test_a_post_of_too_many_bytes_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    with pytest.raises(MediaPostTooLarge, match="at most 0.0 MiB in one post"):
        await _admit(_limits(post=100), session_factory, [60, 41])
    await _admit(_limits(post=100), session_factory, [60, 40])


async def test_a_sender_past_the_bytes_allowance_is_told_when_to_send_again(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    clock = _Clock()
    limits = _limits(clock, burst=150, per_second=10.0)
    await _admit(limits, session_factory, [100])

    with pytest.raises(MediaRateLimited) as refused:
        await _admit(limits, session_factory, [100])
    assert refused.value.first
    assert refused.value.retry_after == pytest.approx(5.0)
    # Another sender has an allowance of their own.
    await _admit(limits, session_factory, [100], sender="sender-b")

    clock.now += 5
    await _admit(limits, session_factory, [100])


async def _room_with_file(
    session_factory: async_sessionmaker[AsyncSession], size: int
) -> Room:
    uri = f"switch-media://{uuid.uuid4().hex}"
    async with session_factory() as session:
        room = Room(
            transport_room_id=f"!media-{uuid.uuid4().hex[:8]}:test",
            name="media",
            description="media",
        )
        session.add(room)
        await session.flush()
        session.add(
            MediaBlob(
                uri=uri,
                content_type="application/octet-stream",
                filename="f.bin",
                size=size,
                data=b"x" * size,
                created_at=datetime.now(UTC) - timedelta(days=2),
            )
        )
        await MessageStore().create(
            session,
            Message(
                room_id=room.id,
                transport_event_id=f"${uuid.uuid4().hex}",
                sender_id="@sender:test",
                event_type="m.room.message",
                msgtype="m.file",
                body="f.bin",
                content={"msgtype": "m.file", "body": "f.bin"},
            ),
            [
                MessageAttachment(
                    uri=uri,
                    filename="f.bin",
                    mimetype="application/octet-stream",
                    size=size,
                )
            ],
        )
        await session.commit()
    return room


async def test_a_workspace_at_its_quota_stores_nothing_until_space_is_freed(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    room = await _room_with_file(session_factory, 900)
    clock = _Clock()
    limits = _limits(clock, quota=1000, post=1000)
    await _admit(limits, session_factory, [100])

    with pytest.raises(WorkspaceMediaFull, match="WORKSPACE_MEDIA_QUOTA_BYTES"):
        await _admit(limits, session_factory, [101])

    # Deleting the room leaves its file to the retention pass's sweep, and
    # then the space is there again.
    async with session_factory() as session:
        await session.execute(delete(Room).where(Room.id == room.id))
        await session.commit()
    with pytest.raises(WorkspaceMediaFull):
        await _admit(limits, session_factory, [101])
    await RetentionService(session_factory, staged_upload_ttl=timedelta(days=1)).apply(
        datetime.now(UTC), timedelta(minutes=1)
    )
    clock.now += RECOUNT_NEAR_QUOTA
    await _admit(limits, session_factory, [101])


async def test_the_stored_total_is_read_once_a_minute_with_this_processs_posts_on_top(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _room_with_file(session_factory, 100)
    clock = _Clock()
    limits = _limits(clock, quota=1000, post=1000, burst=10_000)
    reads = 0
    stored_bytes = limits._media.stored_bytes

    async def counted(session: AsyncSession) -> int:
        nonlocal reads
        reads += 1
        return await stored_bytes(session)

    limits._media.stored_bytes = counted  # type: ignore[method-assign]

    for _ in range(6):
        await _admit(limits, session_factory, [100])
    assert reads == 1
    with pytest.raises(WorkspaceMediaFull, match="already stores 0.0 MiB"):
        await _admit(limits, session_factory, [301])

    # None of the six posts was stored here, so a fresh read finds less.
    clock.now += RECOUNT_AFTER
    await _admit(limits, session_factory, [301])
    assert reads == 2


async def test_a_refusal_for_the_quota_spends_none_of_the_allowance(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _room_with_file(session_factory, 900)
    limits = _limits(quota=1000, burst=150, post=1000)
    with pytest.raises(WorkspaceMediaFull):
        await _admit(limits, session_factory, [150])
    with pytest.raises(WorkspaceMediaFull):
        await _admit(limits, session_factory, [150])
    await _admit(limits, session_factory, [100])


async def test_the_gauges_show_the_fullest_workspace_without_naming_it(
    session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _room_with_file(session_factory, 850)
    limits = _limits(quota=1000, post=1000)
    with caplog.at_level("WARNING", logger="switch_core.delivery.media_limits"):
        await _admit(limits, session_factory, [10])

    readings = {reading.spec: reading for reading in limits.readings()}
    assert readings[MEDIA_STORED_BYTES_LARGEST].value == 860
    assert readings[MEDIA_WORKSPACES_NEAR_QUOTA].value == 1
    assert all(reading.attributes == {} for reading in readings.values())
    assert "past 80% of its" in caplog.text

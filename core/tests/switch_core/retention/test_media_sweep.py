"""The orphaned-file sweep looks at a bounded number of files a pass, and
retention runs in one process at a time.

A pass goes on from where the last one stopped and starts again at the oldest
once it reaches the newest, so with nothing to delete it reads a bounded
number of rows rather than every file, and every file is still looked at
again within a few passes.
"""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    MediaBlob,
    Message,
    MessageAttachment,
    SwitchCoreProcess,
)
from switch_core.db.stores.ownership_lease_store import OwnershipLeaseStore
from switch_core.db.stores.retention_store import (
    MEDIA_START,
    MediaPlace,
    RetentionStore,
)
from switch_core.db.stores.switch_core_process_store import SwitchCoreProcessStore
from switch_core.ownership import Ownership
from switch_core.process_lease import LEASE_TTL
from switch_core.retention import service as retention_service
from switch_core.retention.health import SweepHealth
from switch_core.retention.service import RetentionService
from switch_core.signals import SignalBus
from tests.ownership import process_lease_on
from tests.switch_core.retention.test_service import (
    BUDGET,
    NOW,
    _blob,
    _message,
    _room,
)


async def _quoted_files(
    session_factory: async_sessionmaker[AsyncSession], count: int
) -> None:
    """`count` old files, each quoted by a message that is kept."""
    async with session_factory() as session:
        room = await _room(session, "files")
        for index in range(count):
            uri = f"switch-media://kept-{index}"
            await _blob(session, uri, age_days=10 + index / 100)
            await _message(session, room, f"$m{index}", age_days=1, attachment_uri=uri)
        await session.commit()


def _counting_examined(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Each pass's count of files looked at, appended as it ends."""
    per_page: list[int] = []
    sweep = RetentionStore.delete_unreferenced_media

    async def counted(self: RetentionStore, *args: Any, **kwargs: Any) -> Any:
        page = await sweep(self, *args, **kwargs)
        per_page.append(page.examined)
        return page

    monkeypatch.setattr(RetentionStore, "delete_unreferenced_media", counted)
    return per_page


class TestABoundedSweep:
    async def test_a_pass_with_nothing_orphaned_looks_at_a_bounded_number(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(retention_service, "MEDIA_BATCH", 2)
        monkeypatch.setattr(retention_service, "MEDIA_EXAMINED_PER_PASS", 4)
        await _quoted_files(session_factory, 10)
        per_page = _counting_examined(monkeypatch)
        places: dict[str, MediaPlace] = {TENANT_ZERO_ID: MEDIA_START}

        looked: list[int] = []
        for _ in range(4):
            before = len(per_page)
            result = await RetentionService(session_factory, places).apply(NOW, BUDGET)
            assert result.media == 0
            looked.append(sum(per_page[before:]))

        # Four files a pass, from where the last stopped; the third reaches the
        # newest of the ten, and the fourth starts again at the oldest.
        assert looked == [4, 4, 2, 4]

    async def test_a_file_orphaned_behind_the_sweep_is_found_on_its_next_round(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(retention_service, "MEDIA_BATCH", 2)
        monkeypatch.setattr(retention_service, "MEDIA_EXAMINED_PER_PASS", 4)
        await _quoted_files(session_factory, 6)
        places: dict[str, MediaPlace] = {TENANT_ZERO_ID: MEDIA_START}
        await RetentionService(session_factory, places).apply(NOW, BUDGET)
        # The oldest file stops being quoted, behind where the sweep has got to.
        await _unquote(session_factory, "$m0")

        deleted = 0
        for _ in range(3):
            result = await RetentionService(session_factory, places).apply(NOW, BUDGET)
            deleted += result.media
        async with session_factory() as session:
            uris = set((await session.execute(select(MediaBlob.uri))).scalars())

        assert deleted == 1
        assert "switch-media://kept-0" not in uris
        assert len(uris) == 5


async def _unquote(
    session_factory: async_sessionmaker[AsyncSession], event_id: str
) -> None:
    """Take the attachment off a message, as deleting it would."""
    async with session_factory() as session:
        message_id = await session.scalar(
            select(Message.id).where(Message.transport_event_id == event_id)
        )
        await session.execute(
            delete(MessageAttachment).where(MessageAttachment.message_id == message_id)
        )
        await session.commit()


class TestANewOwner:
    async def test_it_starts_each_tenant_at_a_random_place_not_the_oldest(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A process that takes retention over has no places. Starting each
        tenant at the oldest would look at the oldest files again on every
        handover."""
        await _quoted_files(session_factory, 10)
        per_page = _counting_examined(monkeypatch)
        monkeypatch.setattr(retention_service.random, "random", lambda: 0.5)
        places: dict[str, MediaPlace] = {}

        looked: list[int] = []
        for _ in range(2):
            before = len(per_page)
            await RetentionService(session_factory, places).apply(NOW, BUDGET)
            looked.append(sum(per_page[before:]))

        # From halfway to the newest, then round again from the oldest.
        assert 0 < looked[0] < 10
        assert looked[1] == 10

    async def test_a_one_off_pass_still_starts_at_the_oldest(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await _quoted_files(session_factory, 10)
        per_page = _counting_examined(monkeypatch)
        monkeypatch.setattr(retention_service.random, "random", lambda: 0.5)

        await RetentionService(session_factory).apply(NOW, BUDGET)

        assert sum(per_page) == 10


def _never_listening() -> Any:
    raise AssertionError("these processes' signal buses are never started")


async def test_one_process_runs_retention_and_another_takes_over(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    running: list[str] = []

    async def loop(_factory: Any, _health: Any, **_kwargs: Any) -> None:
        process = asyncio.current_task().get_name()  # type: ignore[union-attr]
        running.append(process)
        try:
            await asyncio.Event().wait()
        finally:
            running.remove(process)

    monkeypatch.setattr(retention_service, "retention_loop", loop)

    processes = []
    for _ in range(2):
        lease = process_lease_on(session_factory)
        await lease.renew()
        ownership = Ownership(
            lease=lease,
            session_factory=session_factory,
            bus=SignalBus(
                session_factory, _never_listening, process_id=lease.process_id
            ),
            store=OwnershipLeaseStore(),
            processes=SwitchCoreProcessStore(),
        )
        kind = retention_service.own_retention(
            ownership, session_factory, SweepHealth(time.monotonic)
        )
        processes.append((lease, ownership, kind))

    for _, ownership, _ in processes:
        await ownership.balance()
    await asyncio.sleep(0)
    holders = [kind for _, _, kind in processes if kind.held()]
    assert len(holders) == 1 and len(running) == 1

    holder = next(p for p in processes if p[2].held())
    other = next(p for p in processes if not p[2].held())
    # The holder dies: its lease lapses and the other process takes retention.
    async with session_factory() as session:
        await session.execute(
            update(SwitchCoreProcess)
            .where(SwitchCoreProcess.id == holder[0].process_id)
            .values(beat_at=func.now() - LEASE_TTL - timedelta(seconds=1))
        )
        await session.commit()
    await other[1].balance()
    await asyncio.sleep(0)
    assert other[2].held() == {retention_service.RETENTION_KEY}
    for _, ownership, _ in processes:
        await ownership.stop()

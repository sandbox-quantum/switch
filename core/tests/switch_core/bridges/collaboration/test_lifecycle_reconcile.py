"""A re-check starts a bridge only from a version of its row not tried here.

Every process re-reads the bridges' rows when a `bridge.changed` signal says
one changed and on a periodic re-check (`bridge_signals.py`). What it starts or
restarts is decided by whether it has started the bridge from that version of
the row already. So a bridge that crashed or failed to start stays down until
it is edited or restarted, as it does with one process, rather than being
tried again every re-check; and an edit made elsewhere is applied here. A
crash on a passing failure (the network, the database pool) is the exception:
it is tried again after a wait.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import exc as sa_exc
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration import lifecycle_service as lifecycle_module
from switch_core.bridges.collaboration.collaboration_core import CollaborationCore
from switch_core.bridges.collaboration.models import BridgeCredentialError
from switch_core.db.models import CollaborationBridge, Room, Tenant
from switch_core.db.stores.room_store import RoomStore
from tests.switch_core.bridges.collaboration.test_lifecycle_tenant_binding import (
    _make_bridge,
    _make_tenant,
    _service,
    _StubAdapter,
    _StubConfig,
)
from tests.switch_core.statement_counts import StatementCounts


async def _bridge(session_factory: async_sessionmaker[AsyncSession]) -> str:
    tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, tenant)
        bridge_id, _ = await _make_bridge(session, tenant_id=tenant)
        await session.commit()
    return bridge_id


async def _edit(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge_id)
            .values(display_name="renamed")
        )
        await session.commit()


async def _set_status(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str, status: str
) -> None:
    async with session_factory() as session:
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge_id)
            .values(status=status)
        )
        await session.commit()


async def test_a_running_bridge_is_left_alone_until_its_row_changes(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The stand-in task below runs until cancelled rather than until its
    # consumer stops, so a stop need not give it the grace a real one gets.
    monkeypatch.setattr(lifecycle_module, "STOP_GRACE_SECONDS", 0.01)
    bridge_id = await _bridge(session_factory)
    service = _service(session_factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)
    starts: list[str] = []

    async def run(bridge_id: str, *_: object) -> None:
        # Running until stopped, as a bridge's task does.
        starts.append(bridge_id)
        await asyncio.Event().wait()

    service._run_bridge = run  # type: ignore[method-assign]
    try:
        await service.reconcile_all()
        await asyncio.sleep(0)
        assert starts == [bridge_id]

        await service.reconcile_all()
        await asyncio.sleep(0)
        assert starts == [bridge_id]

        await _edit(session_factory, bridge_id)
        await service.reconcile_bridge(bridge_id)
        await asyncio.sleep(0)
        assert starts == [bridge_id, bridge_id]
    finally:
        await service.stop_all()


async def test_a_bridge_registered_during_a_recheck_keeps_running(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-check that read the rows before a bridge was registered here must
    not stop it on finding no row for it: the rows are older than the
    registration, and nothing would start it again until the next re-check."""
    monkeypatch.setattr(lifecycle_module, "STOP_GRACE_SECONDS", 0.01)
    await _bridge(session_factory)
    service = _service(session_factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)

    async def run(bridge_id: str, *_: object) -> None:
        await asyncio.Event().wait()

    service._run_bridge = run  # type: ignore[method-assign]
    read, release = asyncio.Event(), asyncio.Event()
    serving = service._serving

    async def read_then_wait(session: AsyncSession, tenant_id: str) -> object:
        rows = await serving(session, tenant_id)
        read.set()
        await release.wait()
        return rows

    service._serving = read_then_wait  # type: ignore[method-assign,assignment]
    try:
        recheck = asyncio.create_task(service.reconcile_all())
        await asyncio.wait_for(read.wait(), 10)

        # As `register` does: the row commits, then the bridge is wanted,
        # settled and started here.
        bridge_id = await _bridge(session_factory)
        async with session_factory() as session:
            row = await session.get(CollaborationBridge, bridge_id)
        assert row is not None
        service._newer(bridge_id, service._stamp())
        service._want(row)
        await service._owned.settle()
        await service.start(bridge_id)
        release.set()
        await asyncio.wait_for(recheck, 10)

        assert bridge_id in service._bridges
    finally:
        await service.stop_all()


async def test_the_recheck_that_began_last_wins_whichever_finishes_first(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A periodic re-check read the bridge as retired, then it was put back
    and a re-read for that began. The re-check finishing first and stopping
    the bridge must not keep the newer re-read from starting it again."""
    monkeypatch.setattr(lifecycle_module, "STOP_GRACE_SECONDS", 0.01)
    bridge_id = await _bridge(session_factory)
    service = _service(session_factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)

    async def run(bridge_id: str, *_: object) -> None:
        await asyncio.Event().wait()

    service._run_bridge = run  # type: ignore[method-assign]
    await service.reconcile_all()
    assert bridge_id in service._bridges
    older_read, older_release = asyncio.Event(), asyncio.Event()
    newer_read, newer_release = asyncio.Event(), asyncio.Event()
    serving = service._serving
    get = service._bridge_store.get

    async with session_factory() as session:
        row = await session.get(CollaborationBridge, bridge_id)
    assert row is not None
    bridge_tenant = row.tenant_id

    async def serving_then_wait(session: AsyncSession, tenant_id: str) -> object:
        rows = await serving(session, tenant_id)
        if tenant_id == bridge_tenant:
            older_read.set()
            await older_release.wait()
        return rows

    async def get_then_wait(session: AsyncSession, wanted: str) -> object:
        row = await get(session, wanted)
        newer_read.set()
        await newer_release.wait()
        return row

    service._serving = serving_then_wait  # type: ignore[method-assign,assignment]
    service._bridge_store.get = get_then_wait  # type: ignore[method-assign,assignment]
    try:
        await _set_status(session_factory, bridge_id, "inactive")
        older = asyncio.create_task(service.reconcile_all())
        await asyncio.wait_for(older_read.wait(), 10)
        await _set_status(session_factory, bridge_id, "active")
        newer = asyncio.create_task(service.reconcile_bridge(bridge_id))
        await asyncio.wait_for(newer_read.wait(), 10)

        older_release.set()
        await asyncio.wait_for(older, 10)
        assert bridge_id not in service._bridges
        newer_release.set()
        await asyncio.wait_for(newer, 10)

        assert bridge_id in service._bridges
    finally:
        await service.stop_all()


async def test_a_bridge_that_failed_to_start_is_tried_again_only_once_edited(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """No adapter is registered for the bridge's platform, so every start
    fails before anything runs."""
    bridge_id = await _bridge(session_factory)
    service = _service(session_factory)
    attempts: list[str] = []
    start = service._start_bridge

    async def counted(bridge_id: str) -> None:
        attempts.append(bridge_id)
        await start(bridge_id)

    service._start_bridge = counted  # type: ignore[method-assign]
    try:
        await service.reconcile_all()
        await service.reconcile_all()
        assert attempts == [bridge_id]

        await _edit(session_factory, bridge_id)
        await service.reconcile_all()
        assert attempts == [bridge_id, bridge_id]
    finally:
        await service.stop_all()


async def test_a_crashed_bridge_is_forgotten_once_its_row_is_no_longer_active(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A bridge whose task died is out of the running set but still expected,
    so it reads as crashed. Once its row is retired it has to stop reading so,
    even in a process that no longer wants it, or the bridges check stays red
    until the process restarts."""
    bridge_id = await _bridge(session_factory)
    service = _service(session_factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)

    async def crash(started_id: str, *_: object) -> None:
        # What `_run_bridge`'s handler does with a bridge that raised.
        service._bridges.pop(started_id, None)

    service._run_bridge = crash  # type: ignore[method-assign]
    try:
        await service.start(bridge_id)
        await asyncio.sleep(0)
        assert [name for _, name in service.crashed()] == ["MM"]
        assert not service._owned.wants(bridge_id)

        async with session_factory() as session:
            await session.execute(
                update(CollaborationBridge)
                .where(CollaborationBridge.id == bridge_id)
                .values(status="inactive")
            )
            await session.commit()
        await service.reconcile_all()

        assert service.crashed() == []
        assert service.expected_count() == 0
    finally:
        await service.stop_all()


async def _crashing_start(
    monkeypatch: pytest.MonkeyPatch, failures: list[BaseException]
) -> list[int]:
    """`CollaborationCore.start` raises each of `failures` in turn, then runs
    until stopped."""
    calls: list[int] = []

    async def start(self: object) -> None:
        calls.append(len(calls))
        if failures:
            raise failures.pop(0)
        await asyncio.Event().wait()

    monkeypatch.setattr(lifecycle_module.CollaborationCore, "start", start)
    monkeypatch.setattr(lifecycle_module, "CRASH_RETRY_DELAYS", (0.01,))
    return calls


async def test_a_bridge_that_crashed_on_a_passing_failure_is_tried_again(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On pilot the database pool ran out for a minute while a bridge was
    starting, and nothing tried it again until the next deploy."""
    monkeypatch.setattr(lifecycle_module, "STOP_GRACE_SECONDS", 0.01)
    pool_ran_out = sa_exc.TimeoutError("QueuePool limit reached")
    calls = await _crashing_start(monkeypatch, [pool_ran_out, pool_ran_out])
    bridge_id = await _bridge(session_factory)
    service = _service(session_factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)
    try:
        await service.start(bridge_id)
        for _ in range(100):
            if service._running(bridge_id) is not None and len(calls) == 3:
                break
            await asyncio.sleep(0.01)

        assert len(calls) == 3
        assert service.crashed() == []
    finally:
        await service.stop_all()


async def test_a_bridge_whose_credentials_were_rejected_is_not_tried_again(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = await _crashing_start(
        monkeypatch, [BridgeCredentialError("account_inactive")]
    )
    bridge_id = await _bridge(session_factory)
    service = _service(session_factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)
    try:
        await service.start(bridge_id)
        await asyncio.sleep(0.1)

        assert len(calls) == 1
        assert [name for _, name in service.crashed()] == ["MM"]
        assert service._crash_retries == {}
    finally:
        await service.stop_all()


async def test_a_bridge_that_crashed_after_its_adapter_started_stops_it(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The database blipped after the adapter came up, and the bridge was
    tried again. The first adapter's connection, a Signal event stream say,
    must not go on reading beside the new one's."""
    monkeypatch.setattr(lifecycle_module, "STOP_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(lifecycle_module, "CRASH_RETRY_DELAYS", (0.01,))
    started: list[_StubAdapter] = []
    stopped: list[_StubAdapter] = []
    failures = [sa_exc.OperationalError("SELECT 1", {}, Exception("connection lost"))]

    class _Recorded(_StubAdapter):
        async def start(self, *a: object, **k: object) -> None:
            started.append(self)

        async def stop(self, *a: object, **k: object) -> None:
            stopped.append(self)

    async def start(self: CollaborationCore) -> None:
        await self._adapter.start()  # type: ignore[call-arg]
        if failures:
            raise failures.pop(0)
        await asyncio.Event().wait()

    monkeypatch.setattr(lifecycle_module.CollaborationCore, "start", start)
    bridge_id = await _bridge(session_factory)
    service = _service(session_factory)
    service.register_adapter("mattermost", _Recorded, _StubConfig)
    try:
        await service.start(bridge_id)
        for _ in range(100):
            if len(started) == 2:
                break
            await asyncio.sleep(0.01)

        assert len(started) == 2
        assert stopped == [started[0]]
    finally:
        await service.stop_all()


async def test_a_bridge_started_while_its_crashed_copy_stops_does_not_stop_it_again(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bridge crashed, and its adapter is still stopping (a Signal one
    saving its stream position, say) when a re-check starts the bridge
    again. The crashed copy is stopped once, by its own task: the start
    builds the bridge afresh rather than stopping that copy a second time,
    and reporting it disconnected again, as it goes."""
    monkeypatch.setattr(lifecycle_module, "STOP_GRACE_SECONDS", 0.01)
    started: list[_StubAdapter] = []
    stopping: list[_StubAdapter] = []
    stopped = asyncio.Event()
    failures = [BridgeCredentialError("refused")]

    class _SlowToStop(_StubAdapter):
        async def start(self, *a: object, **k: object) -> None:
            started.append(self)

        async def stop(self, *a: object, **k: object) -> None:
            stopping.append(self)
            await stopped.wait()

    async def start(self: CollaborationCore) -> None:
        await self._adapter.start()  # type: ignore[call-arg]
        if failures:
            raise failures.pop(0)
        await asyncio.Event().wait()

    monkeypatch.setattr(lifecycle_module.CollaborationCore, "start", start)
    bridge_id = await _bridge(session_factory)
    service = _service(session_factory)
    service.register_adapter("mattermost", _SlowToStop, _StubConfig)
    again: asyncio.Task[None] | None = None
    try:
        await service.start(bridge_id)
        for _ in range(100):
            if stopping:
                break
            await asyncio.sleep(0.01)
        assert stopping == started == [started[0]]

        again = asyncio.create_task(service.start(bridge_id))
        for _ in range(100):
            if len(started) == 2 or len(stopping) == 2:
                break
            await asyncio.sleep(0.01)

        assert stopping == [started[0]], "the crashed copy was stopped again"
        assert len(started) == 2
        assert service._running(bridge_id) is not None
        assert service._running(bridge_id).adapter is started[1]  # type: ignore[union-attr]
        connected = bridge_id in service._connected

        stopped.set()
        await again
        again = None
        for _ in range(10):
            await asyncio.sleep(0.01)
        assert service._running_adapter_classes.get(bridge_id) is _SlowToStop, (
            "the crashed copy's stop undid what the new start recorded"
        )
        assert (bridge_id in service._connected) == connected
    finally:
        stopped.set()
        if again is not None:
            await again
        await service.stop_all()


async def _set_archived(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str, *, archived: bool
) -> None:
    """Archive or restore the workspace `bridge_id` is in."""
    async with session_factory() as session:
        bridge = await session.get(CollaborationBridge, bridge_id)
        assert bridge is not None
        await session.execute(
            update(Tenant)
            .where(Tenant.id == bridge.tenant_id)
            .values(archived_at=datetime.now(UTC) if archived else None)
        )
        await session.commit()


async def test_a_bridge_stops_while_its_workspace_is_archived_and_starts_on_restore(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lifecycle_module, "STOP_GRACE_SECONDS", 0.01)
    bridge_id = await _bridge(session_factory)
    service = _service(session_factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)
    starts: list[str] = []

    async def run(bridge_id: str, *_: object) -> None:
        starts.append(bridge_id)
        await asyncio.Event().wait()

    service._run_bridge = run  # type: ignore[method-assign]
    try:
        await service.reconcile_bridge(bridge_id)
        await asyncio.sleep(0)
        assert starts == [bridge_id]

        await _set_archived(session_factory, bridge_id, archived=True)
        await service.reconcile_bridge(bridge_id)
        assert service._running(bridge_id) is None
        assert not service._owned.wants(bridge_id)
        assert bridge_id not in service._started_rows

        # A re-check while it is archived does not start it again either.
        await service.reconcile_all()
        await asyncio.sleep(0)
        assert starts == [bridge_id]

        await _set_archived(session_factory, bridge_id, archived=False)
        await service.reconcile_bridge(bridge_id)
        await asyncio.sleep(0)
        assert starts == [bridge_id, bridge_id]
        assert service._running(bridge_id) is not None
    finally:
        await service.stop_all()


async def test_start_all_wants_no_bridge_of_an_archived_workspace(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    live = await _bridge(session_factory)
    archived = await _bridge(session_factory)
    await _set_archived(session_factory, archived, archived=True)
    service = _service(session_factory)

    await service.start_all()

    assert service._owned.wants(live)
    assert not service._owned.wants(archived)


async def test_an_archived_workspaces_bridge_is_refused_a_start_not_remembered(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Refused before the row is recorded as started from, so the same row
    starts it once the workspace is restored."""
    bridge_id = await _bridge(session_factory)
    await _set_archived(session_factory, bridge_id, archived=True)
    service = _service(session_factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)
    try:
        with pytest.raises(ValueError, match="archived workspace"):
            await service.start(bridge_id)

        assert bridge_id not in service._started_rows
        assert service._running(bridge_id) is None
    finally:
        await service.stop_all()


async def test_a_restart_in_an_archived_workspace_leaves_the_bridge_stopped(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """An organization admin may still enter an archived workspace and edit
    a bridge there, which restarts it: the edit is kept for the restore, not
    answered with an error."""
    bridge_id = await _bridge(session_factory)
    await _set_archived(session_factory, bridge_id, archived=True)
    service = _service(session_factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)
    announced: list[str] = []

    class _Signals:
        def restarted(self, bridge_id: str) -> None:
            announced.append(bridge_id)

    service.use_signals(_Signals())  # type: ignore[arg-type]
    try:
        await service.restart(bridge_id)

        assert service._running(bridge_id) is None
        assert bridge_id not in service._started_rows
        assert announced == []
    finally:
        await service.stop_all()


async def test_reconcile_and_announce_tells_every_other_process_too(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Archiving changes the bridge's workspace and not its row, so nothing
    else would announce it."""
    monkeypatch.setattr(lifecycle_module, "STOP_GRACE_SECONDS", 0.01)
    bridge_id = await _bridge(session_factory)
    service = _service(session_factory)
    service.register_adapter("mattermost", _StubAdapter, _StubConfig)
    announced: list[str] = []

    class _Signals:
        def changed(self, bridge_id: str) -> None:
            announced.append(bridge_id)

    async def run(bridge_id: str, *_: object) -> None:
        await asyncio.Event().wait()

    service._run_bridge = run  # type: ignore[method-assign]
    service.use_signals(_Signals())  # type: ignore[arg-type]
    try:
        await service.reconcile_bridge(bridge_id)
        await _set_archived(session_factory, bridge_id, archived=True)

        await service.reconcile_and_announce(bridge_id)

        assert service._running(bridge_id) is None
        assert announced == [bridge_id]
    finally:
        await service.stop_all()


def _mapping_bridge(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str, bridge_id: str
) -> CollaborationCore:
    """A bridge with only what mapping its rooms to channels uses."""
    bridge = object.__new__(CollaborationCore)
    bridge._session_factory = session_factory
    bridge._bridge_id = bridge_id
    bridge._bridge_tenant_id = tenant_id
    bridge._room_store = RoomStore()
    bridge._room_to_channel = {}
    bridge._channel_to_room = {}
    bridge._room_tenants = {}
    bridge._channel_map_fingerprint = None
    bridge._mapping_stamps = 0
    bridge._mapping_stamped = {}
    bridge._reloaded_stamp = 0
    return bridge


async def test_a_room_recheck_with_nothing_changed_reads_no_room(
    session_factory: async_sessionmaker[AsyncSession],
    statement_counts: StatementCounts,
) -> None:
    """The bridge maps its rooms in full once; after that a re-check that
    finds them as they were is one aggregate, however many rooms there are,
    and a channel changed with no signal is mapped on the next one."""
    tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, tenant)
        bridge_id, _ = await _make_bridge(session, tenant_id=tenant)
        rooms = [
            Room(
                tenant_id=tenant,
                transport_room_id=f"!room-{i}-{uuid.uuid4().hex[:8]}:test",
                name=f"room {i}",
                description="",
                bridge_id=bridge_id,
                external_channel_id=f"C{i}",
            )
            for i in range(5)
        ]
        session.add_all(rooms)
        await session.commit()
        first = (rooms[0].id, rooms[0].transport_room_id)
    bridge = _mapping_bridge(session_factory, tenant, bridge_id)

    await bridge.recheck_channel_map()
    assert len(bridge._room_to_channel) == 5
    with statement_counts.scope("quiet") as quiet:
        await bridge.recheck_channel_map()

    async with session_factory() as session:
        await session.execute(
            update(Room).where(Room.id == first[0]).values(external_channel_id="moved")
        )
        await session.commit()
    await bridge.recheck_channel_map()

    reads = [s for s in quiet.statements if "set_config" not in s]
    assert len(reads) == 1
    assert "count(" in reads[0]
    assert bridge._room_to_channel[first] == "moved"


async def test_a_lookup_that_read_before_an_unlink_does_not_stay_mapped(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A lookup reads a room's row, the room is unlinked and the bridge maps
    its rooms again, and only then does the lookup install what it read. The
    next re-check reads the rooms in full and drops the stale mapping."""
    tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        await _make_tenant(session, tenant)
        bridge_id, _ = await _make_bridge(session, tenant_id=tenant)
        room = Room(
            tenant_id=tenant,
            transport_room_id=f"!room-{uuid.uuid4().hex[:8]}:test",
            name="room",
            description="",
            bridge_id=bridge_id,
            external_channel_id="C1",
        )
        session.add(room)
        await session.commit()
        read_before_the_unlink = Room(
            id=room.id,
            tenant_id=tenant,
            transport_room_id=room.transport_room_id,
            name="room",
            description="",
            bridge_id=bridge_id,
            external_channel_id="C1",
        )
        transport_room_id = room.transport_room_id
        room_id = room.id
    bridge = _mapping_bridge(session_factory, tenant, bridge_id)

    async with session_factory() as session:
        await session.execute(
            update(Room)
            .where(Room.id == room_id)
            .values(bridge_id=None, external_channel_id=None)
        )
        await session.commit()
    await bridge.recheck_channel_map()
    assert bridge._room_to_channel == {}

    class _ReadEarlier(RoomStore):
        async def get_by_transport_room_id(
            self, session: AsyncSession, transport_room_id: str
        ) -> Room | None:
            return read_before_the_unlink

    bridge._room_store = _ReadEarlier()
    assert await bridge._channel_for_room(transport_room_id) == "C1"
    bridge._room_store = RoomStore()

    await bridge.recheck_channel_map()
    assert bridge._room_to_channel == {}

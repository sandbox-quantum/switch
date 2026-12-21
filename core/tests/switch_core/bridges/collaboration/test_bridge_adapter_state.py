"""What an adapter keeps between runs (`adapter_state`): handed to it at every
start, saved only while the bridge's lease is still the one its adapter was
started under (as the adapter stops for a hand-over too), and never a reason
to rebuild a copy.

Two processes on one real database, as in `test_bridge_ownership.py`, with a
bridge on a platform whose adapter keeps state (`KeepingChat`).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.lifecycle_service import (
    BRIDGE_CONNECTIONS,
    AdapterStateNotSaved,
)
from switch_core.db.models import CollaborationBridge, OwnershipLease
from tests.switch_core.bridges.collaboration.bridge_processes import (
    CHAT,
    KEEPING_CHAT,
    TIMEOUT,
    Bridge,
    Chat,
    KeepingChat,
    Platform,
    Process,
    add_bridge,
    process_on,
)


@pytest.fixture
def platform() -> Platform:
    platform = Platform()
    Chat.platform = platform
    return platform


@pytest.fixture
async def processes() -> AsyncIterator[list[Process]]:
    started: list[Process] = []
    try:
        yield started
    finally:
        for process in started:
            await process.stop()


async def _bridge(
    session_factory: async_sessionmaker[AsyncSession], bridge_type: str
) -> Bridge:
    bridge = await add_bridge(session_factory)
    async with session_factory() as session:
        await session.execute(
            update(CollaborationBridge)
            .where(CollaborationBridge.id == bridge.bridge_id)
            .values(type=bridge_type, adapter_state={"position": "7"})
        )
        await session.commit()
    return bridge


async def _boot_two(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
    processes: list[Process],
    bridge_id: str,
) -> tuple[Process, Process]:
    for _ in range(2):
        process = await process_on(postgres_url, session_factory)
        processes.append(process)
        await process.boot()
    for process in processes:
        await process.ownership.balance()
    for process in processes:
        await process.settled()
    holders = [p for p in processes if p.bridges.holds(bridge_id)]
    assert len(holders) == 1
    holder = holders[0]
    quiet = next(p for p in processes if p is not holder)
    return holder, quiet


async def _eventually(check: Callable[[], bool]) -> None:
    async with asyncio.timeout(TIMEOUT):
        while not check():
            await asyncio.sleep(0.02)


async def _stored(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str
) -> object:
    async with session_factory() as session:
        return await session.scalar(
            select(CollaborationBridge.adapter_state).where(
                CollaborationBridge.id == bridge_id
            )
        )


async def _take_over(
    session_factory: async_sessionmaker[AsyncSession], bridge_id: str, process_id: str
) -> None:
    """Move the bridge's lease to `process_id` with a new token, as that
    process's claim does once the holder's process lease has lapsed."""
    async with session_factory() as session:
        await session.execute(
            update(OwnershipLease)
            .where(
                OwnershipLease.kind == BRIDGE_CONNECTIONS,
                OwnershipLease.key == bridge_id,
            )
            .values(process_id=process_id, token=OwnershipLease.token + 1)
        )
        await session.commit()


class TestAdapterState:
    async def test_the_holder_saves_and_a_quiet_copy_cannot(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
    ) -> None:
        bridge = await _bridge(session_factory, KEEPING_CHAT)
        holder, quiet = await _boot_two(
            postgres_url, session_factory, processes, bridge.bridge_id
        )
        await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))
        held = holder.bridges.get(bridge.bridge_id)
        copy = quiet.bridges.get(bridge.bridge_id)
        assert held is not None and copy is not None

        assert held.adapter.adapter_state == {"position": "7"}
        assert copy.adapter.adapter_state == {"position": "7"}

        await held.adapter.save_adapter_state({"position": "8"})
        assert await _stored(session_factory, bridge.bridge_id) == {"position": "8"}

        with pytest.raises(AdapterStateNotSaved):
            await copy.adapter.save_adapter_state({"position": "1"})
        assert await _stored(session_factory, bridge.bridge_id) == {"position": "8"}

    async def test_a_holder_taken_over_saves_nothing(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
    ) -> None:
        """Another process claimed the bridge's lease, while this one still
        runs it as if it held it: what its adapter saves is refused, and what
        was stored stays for the new holder."""
        bridge = await _bridge(session_factory, KEEPING_CHAT)
        holder, other = await _boot_two(
            postgres_url, session_factory, processes, bridge.bridge_id
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None
        await held.adapter.save_adapter_state({"position": "8"})

        await _take_over(session_factory, bridge.bridge_id, other.lease.process_id)

        assert holder.bridges.holds(bridge.bridge_id)
        with pytest.raises(AdapterStateNotSaved):
            await held.adapter.save_adapter_state({"position": "1"})
        assert await _stored(session_factory, bridge.bridge_id) == {"position": "8"}

    async def test_a_take_over_waits_for_a_save_under_way(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A process claims the bridge while the holder's save is written but
        not yet committed: its claim waits for the commit, so what it reads
        next is what the holder saved, not what was stored before."""
        bridge = await _bridge(session_factory, KEEPING_CHAT)
        holder, other = await _boot_two(
            postgres_url, session_factory, processes, bridge.bridge_id
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None
        store = holder.bridges._bridge_store
        set_adapter_state = store.set_adapter_state
        taking_over: list[asyncio.Task[object]] = []

        async def take_over_and_read() -> object:
            await _take_over(session_factory, bridge.bridge_id, other.lease.process_id)
            return await _stored(session_factory, bridge.bridge_id)

        async def written_then_taken_over(
            session: AsyncSession, bridge_id: str, state: dict[str, object]
        ) -> None:
            await set_adapter_state(session, bridge_id, state)
            task = asyncio.create_task(take_over_and_read())
            taking_over.append(task)
            await asyncio.wait({task}, timeout=0.3)

        monkeypatch.setattr(store, "set_adapter_state", written_then_taken_over)
        await held.adapter.save_adapter_state({"position": "9"})

        [task] = taking_over
        assert await asyncio.wait_for(task, TIMEOUT) == {"position": "9"}

    async def test_saving_restarts_no_copy(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
    ) -> None:
        bridge = await _bridge(session_factory, KEEPING_CHAT)
        holder, quiet = await _boot_two(
            postgres_url, session_factory, processes, bridge.bridge_id
        )
        await _eventually(lambda: quiet.bridges.is_connected(bridge.bridge_id))
        running = [p.bridges.get(bridge.bridge_id) for p in (holder, quiet)]
        held = running[0]
        assert held is not None

        await held.adapter.save_adapter_state({"position": "9"})
        for process in (holder, quiet):
            await process.bridges.reconcile_all()

        assert [p.bridges.get(bridge.bridge_id) for p in (holder, quiet)] == running

    async def test_a_restart_and_the_next_holder_read_what_was_saved(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
    ) -> None:
        bridge = await _bridge(session_factory, KEEPING_CHAT)
        holder, other = await _boot_two(
            postgres_url, session_factory, processes, bridge.bridge_id
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None
        await held.adapter.save_adapter_state({"position": "10"})

        await holder.bridges.restart(bridge.bridge_id)
        restarted = holder.bridges.get(bridge.bridge_id)
        assert restarted is not None and restarted is not held
        assert restarted.adapter.adapter_state == {"position": "10"}
        await restarted.adapter.save_adapter_state({"position": "11"})
        # The adapter built before the restart no longer saves.
        with pytest.raises(AdapterStateNotSaved):
            await held.adapter.save_adapter_state({"position": "0"})

        await holder.stop()
        await other.ownership.balance()
        await _eventually(lambda: other.bridges.holds(bridge.bridge_id))
        await _eventually(
            lambda: (
                (running := other.bridges.get(bridge.bridge_id)) is not None
                and running.active
            )
        )
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        assert taken.adapter.adapter_state == {"position": "11"}
        await taken.adapter.save_adapter_state({"position": "12"})
        assert await _stored(session_factory, bridge.bridge_id) == {"position": "12"}

    async def test_what_the_adapter_saves_as_it_is_handed_over_is_read_next(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A shutdown hands the bridge over: its work stops before its lease
        is let go of, and what the adapter saves as it stops (the position it
        reached, say) is what the next holder starts from."""
        bridge = await _bridge(session_factory, KEEPING_CHAT)
        holder, other = await _boot_two(
            postgres_url, session_factory, processes, bridge.bridge_id
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None
        saves_at_stop: list[str] = []
        stop = KeepingChat.stop

        async def saving_stop(adapter: KeepingChat) -> None:
            if adapter is held.adapter:
                try:
                    await adapter.save_adapter_state({"position": "stopped"})
                    saves_at_stop.append("saved")
                except AdapterStateNotSaved as exc:
                    saves_at_stop.append(f"refused: {exc}")
            await stop(adapter)

        monkeypatch.setattr(KeepingChat, "stop", saving_stop)
        await holder.stop()
        await other.ownership.balance()
        await _eventually(
            lambda: (
                (running := other.bridges.get(bridge.bridge_id)) is not None
                and running.active
            )
        )

        assert saves_at_stop == ["saved"]
        taken = other.bridges.get(bridge.bridge_id)
        assert taken is not None
        assert taken.adapter.adapter_state == {"position": "stopped"}

    async def test_an_adapter_that_keeps_no_state_is_given_none(
        self,
        postgres_url: str,
        session_factory: async_sessionmaker[AsyncSession],
        processes: list[Process],
        platform: Platform,
    ) -> None:
        bridge = await _bridge(session_factory, CHAT)
        holder, _ = await _boot_two(
            postgres_url, session_factory, processes, bridge.bridge_id
        )
        held = holder.bridges.get(bridge.bridge_id)
        assert held is not None

        assert held.adapter.adapter_state == {}
        with pytest.raises(RuntimeError, match="set_adapter_state_persister"):
            await held.adapter.save_adapter_state({"position": "1"})

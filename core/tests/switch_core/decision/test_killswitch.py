"""The operator's kill switch reaching a running server: `switch-auto-route`
in one process, a server's decision gate in another, on one database. The
signal turns it at once; the periodic re-read turns it when the signal is
missed."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from switch_core.auto_route_admin import set_switch
from switch_core.db.stores.server_settings_store import ServerSettingsStore
from switch_core.decision.gate import (
    KILLSWITCH_RECHECK_SECONDS,
    DecisionGate,
    KillSwitchWatcher,
)
from switch_core.signals import SignalBus
from tests.routing import open_gate

pytestmark = pytest.mark.no_ambient_tenant

TIMEOUT = 10.0


def _bus(
    postgres_url: str, session_factory: async_sessionmaker[AsyncSession]
) -> SignalBus:
    return SignalBus(
        session_factory,
        lambda: create_async_engine(postgres_url, poolclass=NullPool),
        process_id=str(uuid.uuid4()),
    )


async def _eventually(check: Callable[[], bool]) -> None:
    async with asyncio.timeout(TIMEOUT):
        while not check():
            await asyncio.sleep(0.02)


class Server:
    def __init__(self, gate: DecisionGate, watcher: KillSwitchWatcher) -> None:
        self.gate = gate
        self.watcher = watcher


@pytest.fixture
async def command_bus(
    postgres_url: str, session_factory: async_sessionmaker[AsyncSession]
) -> AsyncIterator[SignalBus]:
    bus = _bus(postgres_url, session_factory)
    await bus.start()
    try:
        yield bus
    finally:
        await bus.stop()


async def _server(
    postgres_url: str,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    recheck_seconds: float,
) -> tuple[Server, SignalBus]:
    gate = open_gate()
    bus = _bus(postgres_url, session_factory)
    watcher = KillSwitchWatcher(
        gate=gate,
        session_factory=session_factory,
        bus=bus,
        recheck_seconds=recheck_seconds,
    )
    await watcher.read()
    await bus.start()
    await asyncio.wait_for(bus.connected.wait(), TIMEOUT)
    watcher.start()
    return Server(gate, watcher), bus


@pytest.fixture
async def server(
    postgres_url: str, session_factory: async_sessionmaker[AsyncSession]
) -> AsyncIterator[Server]:
    # A re-read far slower than the test, so only the signal can turn it.
    running, bus = await _server(postgres_url, session_factory, recheck_seconds=3600)
    try:
        yield running
    finally:
        await running.watcher.stop()
        await bus.stop()


def test_a_missed_signal_costs_at_most_ten_seconds() -> None:
    assert KILLSWITCH_RECHECK_SECONDS == 10.0


async def test_the_signal_turns_a_running_server_off_and_on(
    session_factory: async_sessionmaker[AsyncSession],
    command_bus: SignalBus,
    server: Server,
) -> None:
    assert server.gate.allows_decisions()

    await set_switch(session_factory, command_bus, disabled=True, reason="incident")
    await _eventually(lambda: server.gate.killswitch_off)

    assert not server.gate.allows_decisions()
    assert server.gate.killswitch.reason == "incident"

    await set_switch(session_factory, command_bus, disabled=False, reason=None)
    await _eventually(lambda: not server.gate.killswitch_off)

    assert server.gate.allows_decisions()


async def test_without_a_signal_the_re_read_turns_it(
    postgres_url: str, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    running, bus = await _server(postgres_url, session_factory, recheck_seconds=0.1)
    try:
        async with session_factory() as session:
            await ServerSettingsStore().set_auto_route(
                session, disabled=True, reason="written by hand"
            )
            await session.commit()

        await _eventually(lambda: running.gate.killswitch_off)
    finally:
        await running.watcher.stop()
        await bus.stop()


async def test_a_server_starting_while_it_is_off_starts_off(
    postgres_url: str, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as session:
        await ServerSettingsStore().set_auto_route(
            session, disabled=True, reason="before the restart"
        )
        await session.commit()

    running, bus = await _server(postgres_url, session_factory, recheck_seconds=3600)
    try:
        assert running.gate.killswitch_off
        assert not running.gate.allows_decisions()
    finally:
        await running.watcher.stop()
        await bus.stop()

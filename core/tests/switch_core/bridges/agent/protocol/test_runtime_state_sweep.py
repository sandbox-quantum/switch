"""The runtime-state sweep must not clear a live session (CHOO-1857).

The sweep exists because there is no session-close signal: a session that
crashes while `working` would leave "working on it…" stuck on the bridge
forever. So it collapses to idle any non-idle row whose session looks dead.

"Looks dead" has to be the same union every other reader takes. It was not —
it checked only the `agent_sessions` heartbeat rows, which a client on the push
transport no longer writes. So the sweep cleared the state of a perfectly live
session on every pass, and because the bridge deletes the working message on
idle and posts a fresh one on the next update, the status message was deleted
and recreated on every refresh instead of being edited in place.

That is the bug these tests hold shut. It is worth noting it was invisible from
the server's side: nothing errored, the state was simply reset by something
that believed it was tidying up.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol import agent_core
from switch_core.bridges.agent.protocol.agent_connections import (
    PROTOCOL_VERSION,
    AgentConnectionRegistry,
    ClientDeclaration,
)
from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.bridges.agent.protocol.positions import OWN_EVENTS
from switch_core.db.models import TENANT_ZERO_ID

AGENT = "agent-1"
ROOM = "room-1"


@pytest.fixture(autouse=True)
def _tenant_zero_has_active_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweep visits only the tenants the database says have a row that is
    not idle. The rows here come from the fake store, not the table, so the
    lookup is told the same thing the store is."""

    async def tenant_zero(_session_factory: Any) -> list[str]:
        return [TENANT_ZERO_ID]

    monkeypatch.setattr(agent_core, "tenants_with_active_runtime_states", tenant_zero)


class _RuntimeStateStore:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.cleared: list[tuple[str, str]] = []

    async def get_active(self, _session: Any) -> list[Any]:
        return self.rows

    async def upsert(
        self, _session: Any, agent_id: str, room_id: str, _state: str
    ) -> None:
        self.cleared.append((agent_id, room_id))


class _SessionStore:
    """No heartbeat rows at all — the situation for a migrated client."""

    async def get_live_agent_ids(
        self, _session: Any, _agent_ids: list[str], _room_id: str | None
    ) -> set[str]:
        return set()

    async def live_agent_ids_by_room(
        self, _session: Any, _agent_ids: list[str], _room_ids: list[str]
    ) -> dict[str, set[str]]:
        return {}


def _service(
    session_factory: async_sessionmaker[AsyncSession],
    registry: AgentConnectionRegistry,
    store: _RuntimeStateStore,
) -> AgentCore:
    svc = object.__new__(AgentCore)
    svc.connections = registry
    svc.agent_runtime_state_store = store  # type: ignore[assignment]
    svc.agent_session_store = _SessionStore()  # type: ignore[assignment]
    svc.agent_store = SimpleNamespace(get=_an_agent)  # type: ignore[assignment]
    svc.room_store = SimpleNamespace(get=_a_room)  # type: ignore[assignment]
    # The sweep opens `tenant_session` against a real session, since that is
    # real SQL — the fixture's Postgres, not a hand-rolled fake, is what makes
    # that call answerable at all.
    svc.session_factory = session_factory  # type: ignore[assignment]
    # The emit reaches Matrix and the bridge; the decision to clear is what is
    # under test, and `cleared` records it.
    svc._emit_runtime_state = _noop  # type: ignore[assignment]
    return svc


async def _an_agent(*_a: Any, **_kw: Any) -> Any:
    return SimpleNamespace(
        id=AGENT,
        tenant_id=TENANT_ZERO_ID,
        name="agent",
        integration_profile={},
        metadata_={},
        owner_id=None,
    )


async def _a_room(*_a: Any, **_kw: Any) -> Any:
    return SimpleNamespace(id=ROOM, transport_room_id="!m:server", bridge_id=None)


async def _noop(*_a: Any, **_kw: Any) -> None:
    return None


def _connected(room: str | None) -> AgentConnectionRegistry:
    registry = AgentConnectionRegistry()
    conn = registry.open(
        agent_id=AGENT,
        connection_id="c1",
        scope="single",
        delivery_filter="all",
        spawn_capable=False,
        position={OWN_EVENTS: 0},
        declaration=ClientDeclaration(speaks=PROTOCOL_VERSION),
        expected_generation=None,
    )
    if room:
        registry.claim_room(conn, room)
    return registry


def _row() -> Any:
    # Tenant zero, because that is the tenant the lookup is told has active
    # rows, and one that exists in the fixture's database — the sweep binds it
    # before it asks any store for a tenant's active rows.
    return SimpleNamespace(
        agent_id=AGENT, room_id=ROOM, state="working", tenant_id=TENANT_ZERO_ID
    )


async def test_a_live_connection_in_the_room_is_left_alone(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = _RuntimeStateStore([_row()])

    await _service(session_factory, _connected(ROOM), store).sweep_runtime_states()

    assert store.cleared == []


async def test_a_connection_in_another_room_does_not_protect_this_one(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Otherwise any live session would freeze every room's status message.
    store = _RuntimeStateStore([_row()])

    await _service(
        session_factory, _connected("other-room"), store
    ).sweep_runtime_states()

    assert store.cleared == [(AGENT, ROOM)]


async def test_with_nothing_live_the_sweep_still_clears(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """The sweep's whole purpose: a crashed session must not stay 'working'."""
    store = _RuntimeStateStore([_row()])

    await _service(
        session_factory, AgentConnectionRegistry(), store
    ).sweep_runtime_states()

    assert store.cleared == [(AGENT, ROOM)]

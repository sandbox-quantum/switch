"""What `connect_to_room` tells its caller about the room it just took.

The operation-level counterpart to `test_connect_claims_room`, which covers the
claim helper alone. What is pinned here is the **payload**, because that is
where the original bug lived: the claim was refused, the refusal was swallowed,
and the tool still answered with a full room and no hint that anything had gone
wrong. A caller cannot act on a fact the response does not carry, so the
response is the contract worth testing.

Two sessions of one agent in one room produce exactly this call: the second
session connects while the first still holds the slot.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from switch_core.bridges.agent.callctx import (
    CallContext,
    reset_call_context,
    set_call_context,
)
from switch_core.bridges.agent.operations import definitions
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.protocol.agent_connections import (
    PROTOCOL_VERSION,
    AgentConnectionRegistry,
    ClientDeclaration,
)
from switch_core.bridges.agent.protocol.event_buffer import Reader
from switch_core.bridges.agent.protocol.positions import OWN_EVENTS
from switch_core.db.models import TENANT_ZERO_ID
from switch_core.tenant_context import tenant_scope

AGENT = "agent-1"
ROOM = "room-1"

_PROFILE = {
    "connection_model": "session_addressable",
    "message_exchange": True,
    "pre_invocation_mediation": [],
    "post_invocation_mediation": [],
    "event_reporting": [],
}


class _RecordingSessionStore:
    """Stands in for AgentSessionStore, remembering the binding it was asked for."""

    def __init__(self) -> None:
        self.bindings: list[tuple[str, str, str]] = []

    async def set_connected_room(
        self,
        session: Any,
        agent_id: str,
        room_id: str,
        transport_session_id: str,
        lifecycle: str,
    ) -> None:
        self.bindings.append((agent_id, room_id, transport_session_id))


class _UncountedBuffer:
    """The buffer, as far as connecting reaches it.

    Connecting hands the room's unread count to whoever took the room. What
    that does to the count is the buffer's own business, pinned where the
    buffer is tested, and none of it bears on the payload.
    """

    async def hand_counting_to(
        self, tenant_id: str, agent_id: str, reader: Reader, room_id: str
    ) -> None:
        return None


async def _records_nothing(*_: object) -> None:
    return None


def _protocol(
    registry: AgentConnectionRegistry,
    store: _RecordingSessionStore,
    metadata: dict[str, Any] | None = None,
) -> Any:
    room = SimpleNamespace(
        id=ROOM, name="Room One", description="A room", room_kind=None
    )
    agent = SimpleNamespace(
        id=AGENT, name="agent-one", integration_profile=_PROFILE, metadata_=metadata
    )
    room_model = SimpleNamespace(id=ROOM, name="Room One", bridge_id=None)

    @asynccontextmanager
    async def session_factory():
        yield SimpleNamespace(commit=_noop, get=_noop_get)

    async def _noop(*_a: Any, **_kw: Any) -> None:
        return None

    async def _noop_get(*_a: Any, **_kw: Any) -> None:
        return None

    async def require_room_member(*_a: Any, **_kw: Any):
        return room

    async def list_participants(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    async def list_room_resources(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "reference_types": {},
            "references": [],
            "documents": [],
            "packages": [],
            "linked_rooms": [],
        }

    async def list_room_roles(*_a: Any, **_kw: Any) -> list[Any]:
        return []

    async def list_room_items(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {"items": [_ITEM], "item_types": [_ITEM_TYPE]}

    return SimpleNamespace(
        # Skills off: the room payload carries no room skill index.
        config=SimpleNamespace(feature_flags={}),
        # Recorded in the database by the real agent core; not here.
        note_rooms_used=_records_nothing,
        connections=registry,
        event_buffer=_UncountedBuffer(),
        agent_session_store=store,
        session_factory=session_factory,
        agent_store=SimpleNamespace(get=_returning(agent)),
        room_store=SimpleNamespace(
            get=_returning(room_model), touch_agent_connected=_returning(None)
        ),
        require_room_member=require_room_member,
        list_participants=list_participants,
        list_room_resources=list_room_resources,
        list_room_roles=list_room_roles,
        list_room_items=list_room_items,
    )


_ITEM = {
    "item_id": "item-1",
    "plugin": "store",
    "type": "design",
    "ref": "d1",
    "title": "Home",
    "summary": {},
    "revision": 0,
    "updated_at": "2026-12-18T00:00:00+00:00",
}
_ITEM_TYPE = {
    "plugin": "store",
    "type": "design",
    "instructions": "Open it with a pass.",
    "accesses": ["read", "write"],
}


def _returning(value: Any):
    async def _get(*_a: Any, **_kw: Any) -> Any:
        return value

    return _get


def _open(registry: AgentConnectionRegistry, connection_id: str):
    return registry.open(
        agent_id=AGENT,
        connection_id=connection_id,
        scope="single",
        delivery_filter="all",
        spawn_capable=False,
        position={OWN_EVENTS: 0},
        declaration=ClientDeclaration(speaks=PROTOCOL_VERSION),
        expected_generation=None,
    )


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch):
    registry = AgentConnectionRegistry()
    store = _RecordingSessionStore()
    protocol = _protocol(registry, store)
    init_operations_protocol(protocol)
    # The instruction text is a large, separately-tested surface and none of it
    # bears on the room slot.
    monkeypatch.setattr(definitions, "build_room_instructions", lambda *a, **kw: "")
    yield SimpleNamespace(registry=registry, store=store)
    init_operations_protocol(None)  # type: ignore[arg-type]


async def _connect_as(connection_id: str) -> dict[str, Any]:
    token = set_call_context(
        CallContext(agent_id=AGENT, session_key=connection_id, session=None)
    )
    try:
        # Bound for the call as authenticating the agent binds it for a request.
        with tenant_scope(TENANT_ZERO_ID):
            return await definitions.connect_to_room(
                ROOM, include_general_instructions=False
            )
    finally:
        reset_call_context(token)


@pytest.mark.asyncio
async def test_the_first_session_in_a_room_is_warned_about_nothing(
    harness: Any,
) -> None:
    _open(harness.registry, "session-one")

    result = await _connect_as("session-one")

    assert result["warning"] is None
    assert result["room_id"] == ROOM


@pytest.mark.asyncio
async def test_the_second_session_is_told_it_displaced_the_first(harness: Any) -> None:
    """The response that used to hide this is the one that now carries it.

    Without it the caller has no way to distinguish "I am in the room" from "I
    took the room off something that was working in it".
    """
    _open(harness.registry, "session-one")
    await _connect_as("session-one")
    _open(harness.registry, "session-two")

    result = await _connect_as("session-two")

    assert result["warning"] is not None
    assert "session-one" in result["warning"]
    assert ROOM in result["warning"]


@pytest.mark.asyncio
async def test_a_caller_with_no_live_connection_still_connects(harness: Any) -> None:
    """An MCP transport session has no connection to claim on.

    It is bound by the `agent_sessions` row instead, so the call must succeed
    and report no eviction rather than failing for want of a slot.
    """
    result = await _connect_as("mcp-transport-session")

    assert result["warning"] is None
    assert harness.store.bindings == [(AGENT, ROOM, "mcp-transport-session")]


@pytest.mark.asyncio
async def test_connecting_tells_the_caller_the_rooms_items(harness: Any) -> None:
    result = await _connect_as("session-one")

    assert result["items"] == [_ITEM]
    assert result["item_types"] == [_ITEM_TYPE]


@pytest.mark.asyncio
async def test_connecting_records_the_room_used_before_reading_its_skills(
    harness: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This connect can bring the room inside the agent's counts, so its use
    is recorded first, and the skills listed are what it gets after."""
    order: list[str] = []

    async def noted(*_: object) -> None:
        order.append("recorded the room used")

    async def listed(*_: object) -> list[Any]:
        order.append("read the room's skills")
        return []

    protocol = definitions.get_protocol()
    monkeypatch.setattr(protocol, "note_rooms_used", noted, raising=False)
    monkeypatch.setattr(definitions, "_room_skills_for", listed)
    _open(harness.registry, "session-one")

    await _connect_as("session-one")

    assert order == ["recorded the room used", "read the room's skills"]


@pytest.mark.asyncio
async def test_a_failure_recording_the_room_used_doesnt_fail_the_connect(
    harness: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fails(*_: object) -> None:
        raise RuntimeError("database away")

    protocol = definitions.get_protocol()
    monkeypatch.setattr(protocol, "note_rooms_used", fails, raising=False)
    _open(harness.registry, "session-one")

    result = await _connect_as("session-one")

    assert result["room_id"] == ROOM
    assert "Could not record that agent" in caplog.text

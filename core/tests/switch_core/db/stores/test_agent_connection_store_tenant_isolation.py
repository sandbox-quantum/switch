from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from switch_core.db.stores.agent_connection_store import AgentConnectionStore


def _compile(stmt: object) -> str:
    return str(
        stmt.compile(  # type: ignore[attr-defined]
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


@pytest.mark.asyncio
async def test_replace_slots_scopes_deletes_and_inserts_to_tenant_id() -> None:
    store = AgentConnectionStore()
    mock_session = AsyncMock()

    await store.replace_slots(
        mock_session,
        tenant_id="tenant-a",
        agent_id="common-agent-id",
        claims={"room-1": "conn-1"},
        placements={"session-1": ("room-1", "conn-1")},
    )

    assert mock_session.execute.call_count == 4
    delete_rooms_stmt = mock_session.execute.call_args_list[0][0][0]
    delete_placements_stmt = mock_session.execute.call_args_list[1][0][0]
    insert_rooms_call = mock_session.execute.call_args_list[2][0]
    insert_placements_call = mock_session.execute.call_args_list[3][0]

    compiled_delete_rooms = _compile(delete_rooms_stmt)
    assert "DELETE FROM agent_connection_rooms" in compiled_delete_rooms
    assert "agent_connection_rooms.tenant_id = 'tenant-a'" in compiled_delete_rooms
    assert (
        "agent_connection_rooms.agent_id = 'common-agent-id'" in compiled_delete_rooms
    )

    compiled_delete_placements = _compile(delete_placements_stmt)
    assert "DELETE FROM agent_session_placements" in compiled_delete_placements
    assert (
        "agent_session_placements.tenant_id = 'tenant-a'" in compiled_delete_placements
    )
    assert (
        "agent_session_placements.agent_id = 'common-agent-id'"
        in compiled_delete_placements
    )

    assert insert_rooms_call[1] == [
        {
            "tenant_id": "tenant-a",
            "agent_id": "common-agent-id",
            "room_id": "room-1",
            "connection_id": "conn-1",
        }
    ]
    assert insert_placements_call[1] == [
        {
            "tenant_id": "tenant-a",
            "agent_id": "common-agent-id",
            "session_id": "session-1",
            "room_id": "room-1",
            "connection_id": "conn-1",
        }
    ]


@pytest.mark.asyncio
async def test_replace_slots_empty_claims_and_placements_scopes_deletes_to_tenant_id() -> (
    None
):
    store = AgentConnectionStore()
    mock_session = AsyncMock()

    await store.replace_slots(
        mock_session,
        tenant_id="tenant-b",
        agent_id="common-agent-id",
        claims={},
        placements={},
    )

    assert mock_session.execute.call_count == 2
    delete_rooms_stmt = mock_session.execute.call_args_list[0][0][0]
    delete_placements_stmt = mock_session.execute.call_args_list[1][0][0]

    compiled_delete_rooms = _compile(delete_rooms_stmt)
    assert "agent_connection_rooms.tenant_id = 'tenant-b'" in compiled_delete_rooms
    assert (
        "agent_connection_rooms.agent_id = 'common-agent-id'" in compiled_delete_rooms
    )

    compiled_delete_placements = _compile(delete_placements_stmt)
    assert (
        "agent_session_placements.tenant_id = 'tenant-b'" in compiled_delete_placements
    )
    assert (
        "agent_session_placements.agent_id = 'common-agent-id'"
        in compiled_delete_placements
    )


@pytest.mark.asyncio
async def test_record_open_scopes_conflict_update_to_tenant_and_agent() -> None:
    store = AgentConnectionStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = "conn-1"
    mock_session.execute.return_value = mock_result

    written = await store.record_open(
        mock_session,
        tenant_id="tenant-a",
        connection_id="conn-1",
        agent_id="common-agent-id",
        process_id="proc-1",
        incarnation=1,
        scope="all",
        delivery_filter="addressed",
        spawn_capable=True,
        transport="websocket",
        speaks=10,
        accepts=10,
    )

    assert written is True
    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = _compile(stmt)
    assert "ON CONFLICT (id) DO UPDATE" in compiled
    assert (
        "WHERE agent_connections.tenant_id = 'tenant-a' "
        "AND agent_connections.agent_id = 'common-agent-id'"
    ) in compiled

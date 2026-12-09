from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from switch_core.db.models import CollaborationBridge
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.tenant_context import tenant_scope


@pytest.mark.asyncio
async def test_merge_connection_config_uses_tenant_locked_bridge() -> None:
    store = CollaborationBridgeStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_bridge = CollaborationBridge(
        id="bridge-123",
        tenant_id="tenant-abc",
        type="slack",
        display_name="Slack Bridge",
        connection_config={"existing": "val"},
    )
    mock_result.scalar_one_or_none.return_value = mock_bridge
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        updated = await store.merge_connection_config(
            mock_session, "bridge-123", {"new_key": "new_val"}
        )
        assert updated.connection_config == {"existing": "val", "new_key": "new_val"}
        mock_session.flush.assert_awaited()


@pytest.mark.asyncio
async def test_delete_queries_scoped_to_bound_tenant() -> None:
    store = CollaborationBridgeStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_bridge = CollaborationBridge(
        id="bridge-123",
        tenant_id="tenant-abc",
        type="slack",
        display_name="Slack Bridge",
    )
    mock_result.scalars.return_value.one_or_none.return_value = mock_bridge
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        await store.delete(mock_session, "bridge-123")
        assert mock_session.execute.call_count == 1
        stmt = mock_session.execute.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "collaboration_bridges.id = 'bridge-123'" in compiled
        assert "collaboration_bridges.tenant_id = 'tenant-abc'" in compiled
        mock_session.delete.assert_awaited_once_with(mock_bridge)
        mock_session.flush.assert_awaited_once()

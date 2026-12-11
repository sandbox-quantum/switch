from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from switch_core.db.models import CollaborationBridge, TenantNotBoundError
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.tenant_context import no_tenant, tenant_scope


@pytest.mark.asyncio
async def test_locked_for_config_update_requires_bound_tenant() -> None:
    store = CollaborationBridgeStore()
    mock_session = AsyncMock()

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store._locked_for_config_update(mock_session, "bridge-123")


@pytest.mark.asyncio
async def test_locked_for_config_update_binds_ambient_tenant_in_query() -> None:
    store = CollaborationBridgeStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_bridge = CollaborationBridge(
        id="bridge-123",
        tenant_id="tenant-abc",
        type="slack",
        display_name="Slack Bridge",
    )
    mock_result.scalar_one_or_none.return_value = mock_bridge
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        result = await store._locked_for_config_update(mock_session, "bridge-123")
        assert result is mock_bridge

        # Verify the query executed by session.execute
        assert mock_session.execute.call_count == 1
        stmt = mock_session.execute.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "collaboration_bridges.id = 'bridge-123'" in compiled
        assert "collaboration_bridges.tenant_id = 'tenant-abc'" in compiled
        assert "FOR UPDATE" in compiled


@pytest.mark.asyncio
async def test_locked_for_config_update_raises_value_error_when_bridge_not_found_or_other_tenant() -> (
    None
):
    store = CollaborationBridgeStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        with pytest.raises(ValueError, match="Bridge not found: bridge-other-tenant"):
            await store._locked_for_config_update(mock_session, "bridge-other-tenant")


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
async def test_all_mutations_require_bound_tenant() -> None:
    store = CollaborationBridgeStore()
    mock_session = AsyncMock()

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store.get(mock_session, "b1")
        with pytest.raises(TenantNotBoundError):
            await store.get_many(mock_session, ["b1"])
        with pytest.raises(TenantNotBoundError):
            await store.get_all(mock_session)
        with pytest.raises(TenantNotBoundError):
            await store.get_active(mock_session)
        with pytest.raises(TenantNotBoundError):
            await store.get_default(mock_session)
        with pytest.raises(TenantNotBoundError):
            await store.set_default(mock_session, "b1")
        with pytest.raises(TenantNotBoundError):
            await store.update_status(mock_session, "b1", "inactive")
        with pytest.raises(TenantNotBoundError):
            await store.set_agent_greetings_enabled(mock_session, "b1", False)
        with pytest.raises(TenantNotBoundError):
            await store.set_channel_creation_enabled(mock_session, "b1", False)
        with pytest.raises(TenantNotBoundError):
            await store.set_preconfigured(mock_session, "b1", False)
        with pytest.raises(TenantNotBoundError):
            await store.merge_connection_config(mock_session, "b1", {})
        with pytest.raises(TenantNotBoundError):
            await store.set_service_url(mock_session, "b1", "https://example.com")
        with pytest.raises(TenantNotBoundError):
            await store.set_channel_team(mock_session, "b1", "chan", "team")
        with pytest.raises(TenantNotBoundError):
            await store.replace_team(mock_session, "b1", expected=None, team_id="team")
        with pytest.raises(TenantNotBoundError):
            await store.delete(mock_session, "b1")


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


@pytest.mark.asyncio
async def test_delete_does_not_delete_when_bridge_belongs_to_other_tenant() -> None:
    store = CollaborationBridgeStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.one_or_none.return_value = None
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        await store.delete(mock_session, "bridge-other-tenant")
        assert mock_session.execute.call_count == 1
        stmt = mock_session.execute.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "collaboration_bridges.id = 'bridge-other-tenant'" in compiled
        assert "collaboration_bridges.tenant_id = 'tenant-abc'" in compiled
        mock_session.delete.assert_not_called()

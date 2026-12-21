from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from switch_core.db.models import ApiKey, TenantNotBoundError
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.tenant_context import no_tenant, tenant_scope


@pytest.mark.asyncio
async def test_get_by_user_and_type_requires_bound_tenant() -> None:
    store = ApiKeyStore()
    mock_session = AsyncMock()

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store.get_by_user_and_type(mock_session, "user-123", "agent")


@pytest.mark.asyncio
async def test_get_by_user_and_type_binds_ambient_tenant_in_query() -> None:
    store = ApiKeyStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_key = ApiKey(
        id="key-123",
        tenant_id="tenant-abc",
        user_id="user-123",
        key_hash="hash-123",
        encrypted_key="enc",
        label="test-key",
        type="agent",
    )
    mock_result.scalars.return_value.all.return_value = [mock_key]
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        result = await store.get_by_user_and_type(mock_session, "user-123", "agent")
        assert result == [mock_key]

        assert mock_session.execute.call_count == 1
        stmt = mock_session.execute.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "api_keys.tenant_id = 'tenant-abc'" in compiled
        assert "api_keys.user_id = 'user-123'" in compiled
        assert "api_keys.type = 'agent'" in compiled


@pytest.mark.asyncio
async def test_get_and_delete_require_bound_tenant() -> None:
    store = ApiKeyStore()
    mock_session = AsyncMock()

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store.get(mock_session, "key-123")
        with pytest.raises(TenantNotBoundError):
            await store.delete(mock_session, "key-123")
    mock_session.get.assert_not_called()
    mock_session.execute.assert_not_called()


@pytest.mark.asyncio
async def test_get_scopes_query_to_bound_tenant() -> None:
    store = ApiKeyStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-a"):
        found = await store.get(mock_session, "uuid-key-tenant-b")
        assert found is None
        mock_session.get.assert_not_called()
        assert mock_session.execute.call_count == 1
        stmt = mock_session.execute.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "api_keys.id = 'uuid-key-tenant-b'" in compiled
        assert "api_keys.tenant_id = 'tenant-a'" in compiled

        matching_key = ApiKey(
            id="uuid-key-tenant-a",
            tenant_id="tenant-a",
            user_id="user-123",
            key_hash="hash-123",
            encrypted_key="enc",
            label="test-key",
            type="registration",
        )
        mock_result.scalar_one_or_none.return_value = matching_key
        mock_session.execute.reset_mock()
        found = await store.get(mock_session, "uuid-key-tenant-a")
        assert found is matching_key
        assert mock_session.execute.call_count == 1
        stmt = mock_session.execute.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "api_keys.id = 'uuid-key-tenant-a'" in compiled
        assert "api_keys.tenant_id = 'tenant-a'" in compiled


@pytest.mark.asyncio
async def test_delete_scopes_query_to_bound_tenant() -> None:
    store = ApiKeyStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-a"):
        await store.delete(mock_session, "uuid-key-tenant-b")
        mock_session.get.assert_not_called()
        mock_session.delete.assert_not_called()
        assert mock_session.execute.call_count == 1
        stmt = mock_session.execute.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "api_keys.id = 'uuid-key-tenant-b'" in compiled
        assert "api_keys.tenant_id = 'tenant-a'" in compiled

        matching_key = ApiKey(
            id="uuid-key-tenant-a",
            tenant_id="tenant-a",
            user_id="user-123",
            key_hash="hash-123",
            encrypted_key="enc",
            label="test-key",
            type="registration",
        )
        mock_result.scalar_one_or_none.return_value = matching_key
        mock_session.execute.reset_mock()
        await store.delete(mock_session, "uuid-key-tenant-a")
        assert mock_session.execute.call_count == 1
        stmt = mock_session.execute.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "api_keys.id = 'uuid-key-tenant-a'" in compiled
        assert "api_keys.tenant_id = 'tenant-a'" in compiled
        mock_session.delete.assert_awaited_once_with(matching_key)
        mock_session.flush.assert_awaited_once()

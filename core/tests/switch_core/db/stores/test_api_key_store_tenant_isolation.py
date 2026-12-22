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
async def test_get_scopes_query_to_bound_tenant_and_returns_matching_key() -> None:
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
    mock_result.scalar_one_or_none.return_value = mock_key
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        result = await store.get(mock_session, "key-123")

    assert result is mock_key
    mock_session.get.assert_not_called()
    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "api_keys.id = 'key-123'" in compiled
    assert "api_keys.tenant_id = 'tenant-abc'" in compiled


@pytest.mark.asyncio
async def test_get_returns_none_for_key_belonging_to_other_tenant() -> None:
    store = ApiKeyStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        result = await store.get(mock_session, "key-other-tenant")

    assert result is None
    mock_session.get.assert_not_called()
    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "api_keys.id = 'key-other-tenant'" in compiled
    assert "api_keys.tenant_id = 'tenant-abc'" in compiled


@pytest.mark.asyncio
async def test_delete_scopes_query_to_bound_tenant_and_deletes_matching_key() -> None:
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
    mock_result.scalar_one_or_none.return_value = mock_key
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        await store.delete(mock_session, "key-123")

    mock_session.get.assert_not_called()
    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "api_keys.id = 'key-123'" in compiled
    assert "api_keys.tenant_id = 'tenant-abc'" in compiled
    mock_session.delete.assert_awaited_once_with(mock_key)
    mock_session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_does_not_delete_key_belonging_to_other_tenant() -> None:
    store = ApiKeyStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        await store.delete(mock_session, "key-other-tenant")

    mock_session.get.assert_not_called()
    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "api_keys.id = 'key-other-tenant'" in compiled
    assert "api_keys.tenant_id = 'tenant-abc'" in compiled
    mock_session.delete.assert_not_called()
    mock_session.flush.assert_not_called()

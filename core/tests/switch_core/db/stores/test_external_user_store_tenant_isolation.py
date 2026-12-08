from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from switch_core.account_links import hash_link_code, normalise_link_code
from switch_core.db.models import (
    ExternalUser,
    ExternalUserLinkRequest,
    TenantNotBoundError,
)
from switch_core.db.stores.external_user_store import ExternalUserStore
from switch_core.db.stores.user_store import UserStore
from switch_core.tenant_context import no_tenant, tenant_scope


@pytest.mark.asyncio
async def test_confirm_link_request_propagates_request_tenant_without_bound_tenant() -> (
    None
):
    store = ExternalUserStore()
    mock_session = AsyncMock()
    request = ExternalUserLinkRequest(
        tenant_id="tenant-req-123",
        external_user_id="ext-user-1",
        user_id="switch-user-1",
    )

    with no_tenant():
        await store.confirm_link_request(mock_session, request)

    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "'tenant-req-123'" in compiled
    assert "'ext-user-1'" in compiled
    assert "'switch-user-1'" in compiled
    mock_session.delete.assert_awaited_once_with(request)
    mock_session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_confirm_link_request_uses_request_tenant_over_ambient_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()
    request = ExternalUserLinkRequest(
        tenant_id="tenant-req-123",
        external_user_id="ext-user-1",
        user_id="switch-user-1",
    )

    with tenant_scope("tenant-ambient-other"):
        await store.confirm_link_request(mock_session, request)

    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "'tenant-req-123'" in compiled
    assert "tenant-ambient-other" not in compiled


@pytest.mark.asyncio
async def test_redeem_link_code_confirms_without_bound_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()
    code = "ABCD-EFGH"
    normalised = normalise_link_code(code)
    assert normalised is not None

    external_user = ExternalUser(
        id="ext-user-1",
        tenant_id="tenant-req-123",
        bridge_id="bridge-1",
        external_user_id="U123",
        external_username="alice",
        client_id="client-1",
    )
    request = ExternalUserLinkRequest(
        tenant_id="tenant-req-123",
        external_user_id="ext-user-1",
        user_id="switch-user-1",
        code_hash=hash_link_code(normalised),
    )

    select_result = MagicMock()
    select_result.scalar_one_or_none.return_value = request
    mock_session.execute.side_effect = [select_result, MagicMock()]

    user_store = AsyncMock(spec=UserStore)
    user_store.effective_tenant_role.return_value = "member"

    with no_tenant():
        confirmed = await store.redeem_link_code(
            mock_session, external_user, code, user_store
        )

    assert confirmed is request
    user_store.effective_tenant_role.assert_awaited_once_with(
        mock_session, "tenant-req-123", "switch-user-1"
    )
    assert mock_session.execute.call_count == 2
    insert_stmt = mock_session.execute.call_args_list[1][0][0]
    compiled = str(insert_stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "'tenant-req-123'" in compiled


@pytest.mark.asyncio
async def test_request_link_propagates_external_user_tenant_id() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()
    external_user = ExternalUser(
        id="ext-user-1",
        tenant_id="tenant-ext-123",
        bridge_id="bridge-1",
        external_user_id="U123",
        external_username="alice",
        client_id="client-1",
    )
    expected_request = ExternalUserLinkRequest(
        tenant_id="tenant-ext-123",
        external_user_id="ext-user-1",
        user_id="switch-user-1",
        requested_by_user_id="switch-user-1",
    )
    mock_session.get.return_value = expected_request

    with no_tenant():
        result = await store.request_link(
            mock_session,
            external_user,
            "switch-user-1",
            requested_by_user_id="switch-user-1",
        )

    assert result is expected_request
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "'tenant-ext-123'" in compiled


@pytest.mark.asyncio
async def test_request_link_requires_bound_tenant_when_external_user_has_no_tenant() -> (
    None
):
    store = ExternalUserStore()
    mock_session = AsyncMock()
    external_user = ExternalUser(
        id="ext-user-1",
        bridge_id="bridge-1",
        external_user_id="U123",
        external_username="alice",
        client_id="client-1",
    )

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store.request_link(
                mock_session,
                external_user,
                "switch-user-1",
                requested_by_user_id="switch-user-1",
            )


@pytest.mark.asyncio
async def test_rename_requires_bound_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store.rename(mock_session, "ext-user-1", "new-name")

    mock_session.get.assert_not_called()
    mock_session.execute.assert_not_called()


@pytest.mark.asyncio
async def test_rename_queries_scoped_to_bound_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    external_user = ExternalUser(
        id="ext-user-1",
        tenant_id="tenant-abc",
        bridge_id="bridge-1",
        external_user_id="U123",
        external_username="old-name",
        client_id="client-1",
    )
    mock_result.scalar_one_or_none.return_value = external_user
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        await store.rename(mock_session, "ext-user-1", "new-name")

    assert external_user.external_username == "new-name"
    mock_session.get.assert_not_called()
    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "external_users.id = 'ext-user-1'" in compiled
    assert "external_users.tenant_id = 'tenant-abc'" in compiled


@pytest.mark.asyncio
async def test_rename_does_not_rename_when_user_belongs_to_other_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        await store.rename(mock_session, "ext-user-other-tenant", "attacker-name")

    mock_session.get.assert_not_called()
    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "external_users.id = 'ext-user-other-tenant'" in compiled
    assert "external_users.tenant_id = 'tenant-abc'" in compiled


@pytest.mark.asyncio
async def test_delete_queries_scoped_to_bound_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    external_user = ExternalUser(
        id="ext-user-1",
        tenant_id="tenant-abc",
        bridge_id="bridge-1",
        external_user_id="U123",
        external_username="alice",
        client_id="client-1",
    )
    mock_result.scalar_one_or_none.return_value = external_user
    mock_session.execute.return_value = mock_result

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store.delete(mock_session, "ext-user-1")

    with tenant_scope("tenant-abc"):
        await store.delete(mock_session, "ext-user-1")

    mock_session.get.assert_not_called()
    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "external_users.id = 'ext-user-1'" in compiled
    assert "external_users.tenant_id = 'tenant-abc'" in compiled
    mock_session.delete.assert_awaited_once_with(external_user)
    mock_session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_does_not_delete_when_user_belongs_to_other_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        await store.delete(mock_session, "ext-user-other-tenant")

    mock_session.get.assert_not_called()
    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "external_users.id = 'ext-user-other-tenant'" in compiled
    assert "external_users.tenant_id = 'tenant-abc'" in compiled
    mock_session.delete.assert_not_called()
    mock_session.flush.assert_not_called()


@pytest.mark.asyncio
async def test_delete_by_bridge_queries_scoped_to_bound_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store.delete_by_bridge(mock_session, "bridge-1")

    with tenant_scope("tenant-abc"):
        await store.delete_by_bridge(mock_session, "bridge-1")

    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "external_users.bridge_id = 'bridge-1'" in compiled
    assert "external_users.tenant_id = 'tenant-abc'" in compiled
    mock_session.flush.assert_awaited_once()

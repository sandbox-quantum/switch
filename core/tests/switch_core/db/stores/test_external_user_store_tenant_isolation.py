from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from switch_core.account_links import hash_link_code, normalise_link_code
from switch_core.db.models import (
    ExternalUser,
    ExternalUserClaim,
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
async def test_rename_requires_bound_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store.rename(mock_session, "user-123", "new-username")
    mock_session.get.assert_not_called()
    mock_session.execute.assert_not_called()


@pytest.mark.asyncio
async def test_rename_scopes_query_to_bound_tenant_and_updates_matching_user() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_user = ExternalUser(
        id="user-123",
        tenant_id="tenant-abc",
        bridge_id="bridge-1",
        external_user_id="ext-123",
        external_username="old-username",
        client_id="client-1",
    )
    mock_result.scalar_one_or_none.return_value = mock_user
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        await store.rename(mock_session, "user-123", "new-username")

    mock_session.get.assert_not_called()
    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "external_users.id = 'user-123'" in compiled
    assert "external_users.tenant_id = 'tenant-abc'" in compiled
    assert mock_user.external_username == "new-username"


@pytest.mark.asyncio
async def test_rename_does_not_modify_user_when_belonging_to_other_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()
    mock_result = MagicMock()
    other_tenant_user = ExternalUser(
        id="user-other-tenant",
        tenant_id="tenant-xyz",
        bridge_id="bridge-2",
        external_user_id="ext-999",
        external_username="original-username",
        client_id="client-2",
    )
    mock_result.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        await store.rename(mock_session, "user-other-tenant", "hijacked-username")

    mock_session.get.assert_not_called()
    assert mock_session.execute.call_count == 1
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "external_users.id = 'user-other-tenant'" in compiled
    assert "external_users.tenant_id = 'tenant-abc'" in compiled
    assert other_tenant_user.external_username == "original-username"


@pytest.mark.asyncio
async def test_delete_and_delete_by_bridge_require_and_scope_bound_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store.delete(mock_session, "user-123")
        with pytest.raises(TenantNotBoundError):
            await store.delete_by_bridge(mock_session, "bridge-123")

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        await store.delete(mock_session, "user-other-tenant")
        mock_session.get.assert_not_called()
        mock_session.delete.assert_not_called()
        stmt = mock_session.execute.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "external_users.id = 'user-other-tenant'" in compiled
        assert "external_users.tenant_id = 'tenant-abc'" in compiled

        mock_session.execute.reset_mock()
        await store.delete_by_bridge(mock_session, "bridge-123")
        stmt = mock_session.execute.call_args[0][0]
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "external_users.bridge_id = 'bridge-123'" in compiled
        assert "external_users.tenant_id = 'tenant-abc'" in compiled

        matching_user = ExternalUser(
            id="user-same-tenant",
            tenant_id="tenant-abc",
            bridge_id="bridge-123",
            external_user_id="ext-123",
            external_username="alice",
            client_id="client-123",
        )
        mock_result.scalar_one_or_none.return_value = matching_user
        mock_session.execute.reset_mock()
        await store.delete(mock_session, "user-same-tenant")
        mock_session.delete.assert_awaited_once_with(matching_user)
        mock_session.flush.assert_awaited()


@pytest.mark.asyncio
async def test_get_claim_requires_and_scopes_bound_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store.get_claim(mock_session, "ext-123", "usr-123")
    mock_session.get.assert_not_called()
    mock_session.execute.assert_not_called()

    mock_result = MagicMock()
    expected_claim = ExternalUserClaim(
        tenant_id="tenant-abc",
        external_user_id="ext-123",
        user_id="usr-123",
    )
    mock_result.scalar_one_or_none.return_value = expected_claim
    mock_session.execute.return_value = mock_result

    with tenant_scope("tenant-abc"):
        claim = await store.get_claim(mock_session, "ext-123", "usr-123")

    assert claim is expected_claim
    mock_session.get.assert_not_called()
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "external_user_claims.external_user_id = 'ext-123'" in compiled
    assert "external_user_claims.user_id = 'usr-123'" in compiled
    assert "external_user_claims.tenant_id = 'tenant-abc'" in compiled


@pytest.mark.asyncio
async def test_request_link_requires_and_scopes_bound_tenant() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()
    ext_user = ExternalUser(
        id="ext-123",
        tenant_id="tenant-abc",
        bridge_id="bridge-1",
        external_user_id="U123",
        external_username="alice",
        client_id="client-1",
    )

    with no_tenant():
        with pytest.raises(TenantNotBoundError):
            await store.request_link(
                mock_session, ext_user, "usr-123", requested_by_user_id="usr-123"
            )
    mock_session.get.assert_not_called()
    mock_session.execute.assert_not_called()

    insert_result = MagicMock()
    select_result = MagicMock()
    expected_request = ExternalUserLinkRequest(
        tenant_id="tenant-abc",
        external_user_id="ext-123",
        user_id="usr-123",
        requested_by_user_id="usr-123",
    )
    select_result.scalar_one_or_none.return_value = expected_request
    mock_session.execute.side_effect = [insert_result, select_result]

    with tenant_scope("tenant-abc"):
        request = await store.request_link(
            mock_session, ext_user, "usr-123", requested_by_user_id="usr-123"
        )

    assert request is expected_request
    mock_session.get.assert_not_called()
    assert mock_session.execute.call_count == 2
    select_stmt = mock_session.execute.call_args_list[1][0][0]
    compiled = str(select_stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "external_user_link_requests.external_user_id = 'ext-123'" in compiled
    assert "external_user_link_requests.user_id = 'usr-123'" in compiled
    assert "external_user_link_requests.tenant_id = 'tenant-abc'" in compiled


@pytest.mark.asyncio
async def test_confirm_link_request_inserts_claim_with_request_tenant_id() -> None:
    store = ExternalUserStore()
    mock_session = AsyncMock()
    request = ExternalUserLinkRequest(
        tenant_id="tenant-abc",
        external_user_id="ext-123",
        user_id="usr-123",
        requested_by_user_id="usr-123",
    )

    with no_tenant():
        await store.confirm_link_request(mock_session, request)

    assert mock_session.execute.call_count == 1
    insert_stmt = mock_session.execute.call_args[0][0]
    compiled = str(insert_stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "INSERT INTO external_user_claims" in compiled
    assert "'tenant-abc'" in compiled
    assert "'ext-123'" in compiled
    assert "'usr-123'" in compiled
    mock_session.delete.assert_awaited_once_with(request)
    mock_session.flush.assert_awaited_once()
    mock_session.reset_mock()
    with tenant_scope("tenant-other"):
        await store.confirm_link_request(mock_session, request)

    assert mock_session.execute.call_count == 1
    insert_stmt = mock_session.execute.call_args[0][0]
    compiled = str(insert_stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "INSERT INTO external_user_claims" in compiled
    assert "'tenant-abc'" in compiled
    assert "'tenant-other'" not in compiled

"""`server_settings` against Postgres: a value per key, the auto-route switch
read and written in its shape, and a stored value of another shape refused
rather than read as on or off. Read by the restricted role with no tenant
bound, as every replica reads it."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.stores.server_settings_store import (
    AUTO_ROUTE_DISABLED_KEY,
    AUTO_ROUTE_NEVER_SET,
    ServerSettingsStore,
)
from switch_core.tenant_context import no_tenant
from tests.conftest import RLSHarness

pytestmark = pytest.mark.no_ambient_tenant


async def test_no_row_means_auto_route_is_on(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        assert await ServerSettingsStore().auto_route(session) == AUTO_ROUTE_NEVER_SET


async def test_off_then_on_keeps_the_latest_reason(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = ServerSettingsStore()
    async with session_factory() as session:
        off = await store.set_auto_route(
            session, disabled=True, reason="provider incident"
        )
        await session.commit()
    async with session_factory() as session:
        on = await store.set_auto_route(session, disabled=False, reason=None)
        await session.commit()
    async with session_factory() as session:
        read = await store.auto_route(session)
        row = await store.get(session, AUTO_ROUTE_DISABLED_KEY)

    assert off.disabled and off.reason == "provider incident"
    assert off.updated_at is not None
    assert read == on
    assert not read.disabled and read.reason is None
    assert row is not None and row.value == {"disabled": False, "reason": None}


async def test_a_value_of_another_shape_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    store = ServerSettingsStore()
    async with session_factory() as session:
        await store.put(session, AUTO_ROUTE_DISABLED_KEY, {"disabled": "yes"})
        await session.commit()

    async with session_factory() as session:
        with pytest.raises(ValueError, match="auto_route_disabled"):
            await store.auto_route(session)


async def test_the_restricted_role_reads_and_writes_it_with_no_tenant_bound(
    rls_harness: RLSHarness,
) -> None:
    store = ServerSettingsStore()
    with no_tenant():
        async with rls_harness.restricted() as session:
            await store.set_auto_route(session, disabled=True, reason="drill")
            await session.commit()
        async with rls_harness.restricted() as session:
            read = await store.auto_route(session)

    assert read.disabled and read.reason == "drill"

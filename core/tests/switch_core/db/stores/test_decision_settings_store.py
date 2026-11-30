"""A workspace's decision settings row, on real Postgres: one per workspace,
replaced in place, cleared back to the server default, and invisible to
every other workspace under row-level security."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TENANT_ZERO_ID, DecisionSettings, Tenant
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from tests.conftest import RLSHarness

STORE = DecisionSettingsStore()
TENANT_B = "decision-store-tenant-b"


async def _tenant(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str
) -> None:
    async with session_factory() as session:
        session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
        await session.commit()


async def test_two_workspaces_rows_stay_separate(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _tenant(session_factory, TENANT_B)
    async with session_factory() as session:
        await STORE.save(
            session,
            TENANT_ZERO_ID,
            backend="endpoint",
            endpoint="http://a.test/decide",
            api_key_encrypted="enc-a",
            threshold=0.6,
        )
        await STORE.save(
            session,
            TENANT_B,
            backend="server_default",
            endpoint=None,
            api_key_encrypted=None,
            threshold=0.7,
        )
        await session.commit()

    async with session_factory() as session:
        a = await STORE.get(session, TENANT_ZERO_ID)
        b = await STORE.get(session, TENANT_B)
        assert a is not None and b is not None
        assert (a.backend, a.endpoint, a.api_key_encrypted, a.threshold) == (
            "endpoint",
            "http://a.test/decide",
            "enc-a",
            0.6,
        )
        assert (b.backend, b.endpoint, b.threshold) == ("server_default", None, 0.7)

        await STORE.clear(session, TENANT_ZERO_ID)
        await session.commit()
        cleared = await STORE.get(session, TENANT_ZERO_ID)
        assert cleared is not None
        assert (
            cleared.backend,
            cleared.endpoint,
            cleared.api_key_encrypted,
            cleared.threshold,
        ) == ("server_default", None, None, None)
        b = await STORE.get(session, TENANT_B)
        assert b is not None and b.threshold == 0.7


async def test_a_row_written_without_a_backend_uses_the_server_default(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    # Another of the workspace's settings may create the row on its own.
    async with session_factory() as session:
        await session.execute(
            insert(DecisionSettings).values(tenant_id=TENANT_ZERO_ID, threshold=0.5)
        )
        await session.commit()
        row = await STORE.get(session, TENANT_ZERO_ID)
    assert row is not None and row.backend == "server_default"


async def test_a_save_replaces_the_row_in_place(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        first = await STORE.save(
            session,
            TENANT_ZERO_ID,
            backend="endpoint",
            endpoint="http://a.test/decide",
            api_key_encrypted="enc-1",
            threshold=None,
        )
        stamped = first.updated_at
        await session.commit()
        second = await STORE.save(
            session,
            TENANT_ZERO_ID,
            backend="endpoint",
            endpoint="http://b.test/decide",
            api_key_encrypted=None,
            threshold=0.9,
        )
        await session.commit()
        rows = (await session.scalars(select(DecisionSettings))).all()

    assert len(rows) == 1
    assert second.backend == "endpoint" and second.api_key_encrypted is None
    assert second.updated_at >= stamped


@pytest.mark.parametrize(
    ("backend", "threshold"),
    [
        ("somewhere", None),
        ("none", None),
        ("haiku_anthropic", None),
        ("gemini", None),
        ("server_default", 1.5),
        ("server_default", -0.1),
    ],
)
async def test_the_database_refuses_what_the_routes_refuse(
    session_factory: async_sessionmaker[AsyncSession],
    backend: str,
    threshold: float | None,
) -> None:
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            await STORE.save(
                session,
                TENANT_ZERO_ID,
                backend=backend,
                endpoint=None,
                api_key_encrypted=None,
                threshold=threshold,
            )


async def test_a_workspace_cannot_read_anothers_row_under_row_level_security(
    rls_harness: RLSHarness,
) -> None:
    tenant_a = f"decision-rls-{uuid.uuid4().hex[:8]}"
    await _tenant(rls_harness.owner, tenant_a)
    await _tenant(rls_harness.owner, TENANT_B)
    async with tenant_session(rls_harness.restricted, tenant_a) as session:
        await STORE.save(
            session,
            tenant_a,
            backend="endpoint",
            endpoint="http://a.test/decide",
            api_key_encrypted="enc-a",
            threshold=None,
        )
        await session.commit()

    async with tenant_session(rls_harness.restricted, TENANT_B) as session:
        assert await STORE.get(session, tenant_a) is None
        assert (await session.scalars(select(DecisionSettings))).all() == []
        await STORE.clear(session, tenant_a)
        await session.commit()

    async with tenant_session(rls_harness.restricted, tenant_a) as session:
        row = await STORE.get(session, tenant_a)
        assert row is not None and row.api_key_encrypted == "enc-a"

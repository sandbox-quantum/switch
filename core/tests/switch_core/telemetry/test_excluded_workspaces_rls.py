"""Leaving a workspace out of telemetry, against Postgres: its name is read
bound to it, the daily counts skip it, and an event reported once a change
there commits is left out too (`telemetry/excluded.py`)."""

from __future__ import annotations

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TENANT_ZERO_ID, Tenant
from switch_core.db.session_scope import tenant_session
from switch_core.telemetry import emit_after_commit
from switch_core.telemetry.excluded import ExcludedWorkspaces, workspace_name
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.telemetry.service import TelemetryService
from switch_core.telemetry.snapshot import counted_tenant_ids
from switch_core.tenant_context import tenant_scope
from tests.telemetry_records import RecordingSink

WOKEN = {"trigger": "message"}


async def _name(session_factory: async_sessionmaker[AsyncSession]) -> str:
    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        name = await session.scalar(
            select(Tenant.name).where(Tenant.id == TENANT_ZERO_ID)
        )
    assert name
    return str(name)


def _excluded(
    session_factory: async_sessionmaker[AsyncSession], pattern: str
) -> ExcludedWorkspaces:
    return ExcludedWorkspaces(
        [pattern], lambda tenant_id: workspace_name(session_factory, tenant_id)
    )


async def test_the_daily_counts_skip_a_workspace_left_out_by_name(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    name = await _name(session_factory)

    counted = await counted_tenant_ids(
        session_factory, _excluded(session_factory, name)
    )
    assert TENANT_ZERO_ID not in counted

    # Another pattern, or none, counts it as before.
    other = await counted_tenant_ids(
        session_factory, _excluded(session_factory, "prod-loadtest-*")
    )
    assert TENANT_ZERO_ID in other
    assert TENANT_ZERO_ID in await counted_tenant_ids(session_factory, None)


async def test_an_event_reported_once_a_change_commits_is_left_out_too(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    name = await _name(session_factory)
    sink = RecordingSink()
    service = TelemetryService(
        sink=sink,
        enabled=True,
        client_id="deployment-uuid",
        version="1.0.0",
        telemetry_environment="prod",
        telemetry_internal=False,
        deployment_kind="switch_cloud",
        pseudonyms=Pseudonyms(bytes(32)),
        excluded=_excluded(session_factory, name),
    )
    excluded = service.excluded
    assert excluded is not None
    # Known before the change, as it is for any workspace past its first event.
    assert await excluded.excluded(TENANT_ZERO_ID) is True

    async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
        await session.execute(text("SELECT 1"))
        with tenant_scope(TENANT_ZERO_ID):
            emit_after_commit(session, service, "cloud_machine_woken", WOKEN)
        await session.commit()
    await service.aclose()

    assert sink.sent == []
